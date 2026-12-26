# -*- coding: utf-8 -*-
"""CP03 传输层强制 TLS 1.3 与主机证书 SHA-256 指纹固定（含 TOFU 辅助）。"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import os
import socket
import ssl
import threading
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from cooppeek.core.config import acquire_file_lock, release_file_lock
from cooppeek.core.logging import get_logger
from cooppeek.core.paths import certs_dir
from cooppeek.core.win32 import restrict_file_to_current_user

_CERT_FILENAME = "host.crt"
_KEY_FILENAME = "host.key"
_CERT_VALIDITY_DAYS = 3650
_FP_HEX_LEN = 64
_HEX_CHARS = frozenset("0123456789abcdef")
_AEAD_FALLBACK_CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20:!aNULL:!eNULL:!MD5:!RC4"
_cert_gen_lock = threading.Lock()


class CertificatePinError(ConnectionError):
    """服务端证书缺失、指纹格式非法、指纹不匹配或用户拒绝信任时抛出的 fail-closed 异常。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "",
        expected_fp: str = "",
        peer_fp: str = "",
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.expected_fp = expected_fp
        self.peer_fp = peer_fp


def normalize_fingerprint(fp: str | None) -> str:
    """将 SHA-256 指纹规范化为 64 位小写十六进制；空值返回空串，非法非空值抛 ValueError。"""
    if fp is None:
        return ""
    if not isinstance(fp, str):
        raise ValueError("证书指纹必须是字符串")
    cleaned = fp.strip().replace(":", "").replace(" ", "").lower()
    if not cleaned:
        return ""
    if len(cleaned) != _FP_HEX_LEN or any(ch not in _HEX_CHARS for ch in cleaned):
        raise ValueError("证书指纹不是有效的 64 位 SHA-256 十六进制串")
    return cleaned


def format_fingerprint(fp: str) -> str:
    """将 64 位十六进制指纹格式化为大写冒号分组，便于界面展示与人工核对。"""
    norm = normalize_fingerprint(fp)
    if not norm:
        return ""
    upper = norm.upper()
    return ":".join(upper[i : i + 2] for i in range(0, len(upper), 2))


def cert_fingerprint_from_der(der: bytes) -> str:
    """计算 X.509 DER 证书字节的 SHA-256 十六进制指纹。"""
    if not der:
        raise CertificatePinError("对端未提供 TLS 证书", reason="missing_cert")
    return hashlib.sha256(der).hexdigest()


def cert_fingerprint_from_pem_file(cert_path: str) -> str:
    """读取 PEM 证书文件并计算其 DER 字节的 SHA-256 指纹。"""
    with open(cert_path, "rb") as stream:
        pem_data = stream.read()
    cert = x509.load_pem_x509_certificate(pem_data)
    der = cert.public_bytes(serialization.Encoding.DER)
    return cert_fingerprint_from_der(der)


def _apply_min_tls_version(ctx: ssl.SSLContext) -> None:
    """优先强制 TLS 1.3；若底层 OpenSSL 缺少 TLS 1.3 则退回 TLS 1.2 + AEAD 套件。"""
    if getattr(ssl, "HAS_TLSv1_3", False):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    else:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers(_AEAD_FALLBACK_CIPHERS)
    if hasattr(ssl, "OP_NO_COMPRESSION"):
        ctx.options |= ssl.OP_NO_COMPRESSION


def build_server_ssl_context(cert_path: str, key_path: str) -> ssl.SSLContext:
    """构建共享端强制 TLS 1.3 服务端上下文。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    _apply_min_tls_version(ctx)
    # 禁用 TLS 1.3 会话票据，避免握手后额外下发 NewSessionTicket 记录干扰 select 事件循环。
    if hasattr(ctx, "num_tickets"):
        ctx.num_tickets = 0
    ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    return ctx


def build_client_ssl_context() -> ssl.SSLContext:
    """构建观看端 TLS 1.3 客户端上下文（跳过公网 CA 校验，改由握手后强制指纹固定验证）。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # 共享端运行在局域网 IP 或临时 SakuraFrp 端口上，无法使用公网 CA/域名，安全边界由 SHA-256 指纹固定保证。
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    _apply_min_tls_version(ctx)
    return ctx


def _write_atomic(
    path: str,
    data: bytes,
    *,
    mode: int,
    restrict_to_current_user: bool = False,
) -> None:
    """以受限权限原子写入密钥/证书文件，防止半写或临时文件残留。"""
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    fd = -1
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, mode)
        if restrict_to_current_user:
            # 先收紧临时文件权限再写入私钥字节，消除 Windows 继承 ACL 下的短暂明文暴露窗口。
            if not restrict_file_to_current_user(tmp):
                raise OSError("无法设置仅当前用户可访问的密钥临时文件权限：%s" % tmp)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if not restrict_to_current_user:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        os.replace(tmp, path)
        if restrict_to_current_user:
            if not restrict_file_to_current_user(path):
                raise OSError("无法设置仅当前用户可访问的密钥文件权限：%s" % path)
        else:
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _generate_self_signed_cert() -> tuple[bytes, bytes, str]:
    """生成 ECDSA P-256 私钥与自签名 X.509 证书，返回 (cert_pem, key_pem, fp_hex)。"""
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CoopPeek"),
            x509.NameAttribute(NameOID.COMMON_NAME, "CoopPeek Host"),
        ]
    )
    san = x509.SubjectAlternativeName(
        [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
            x509.IPAddress(ipaddress.IPv6Address("::1")),
        ]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=_CERT_VALIDITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(san, critical=False)
        .sign(private_key=key, algorithm=hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    fp = cert_fingerprint_from_der(cert.public_bytes(serialization.Encoding.DER))
    return cert_pem, key_pem, fp


def _existing_cert_valid(cert_path: str, key_path: str) -> str | None:
    """校验磁盘上已有的证书与私钥是否匹配且可加载，有效则返回其 SHA-256 指纹。"""
    if not (os.path.isfile(cert_path) and os.path.isfile(key_path)):
        return None
    try:
        build_server_ssl_context(cert_path, key_path)
        fp = cert_fingerprint_from_pem_file(cert_path)
        if not restrict_file_to_current_user(key_path):
            get_logger().warning("收紧现有主机 TLS 私钥权限失败：%s", key_path)
        return fp
    except Exception as exc:
        get_logger().warning("现有主机 TLS 证书无效或已损坏，将重新生成：%s", exc)
        return None


def ensure_host_certificate(cert_dir: str | None = None) -> tuple[str, str, str]:
    """确保主机本地 TLS 证书与私钥已持久化，返回 (cert_path, key_path, sha256_hex)。"""
    target_dir = certs_dir() if cert_dir is None else cert_dir
    os.makedirs(target_dir, exist_ok=True)
    cert_path = os.path.join(target_dir, _CERT_FILENAME)
    key_path = os.path.join(target_dir, _KEY_FILENAME)

    with _cert_gen_lock:
        existing_fp = _existing_cert_valid(cert_path, key_path)
        if existing_fp is not None:
            get_logger().info(
                "已加载主机 TLS 证书（SHA-256 指纹: %s）",
                format_fingerprint(existing_fp),
            )
            return cert_path, key_path, existing_fp

        lock_target = os.path.join(target_dir, "host.tls")
        lock_fd = acquire_file_lock(lock_target, timeout=5.0)
        try:
            # 加锁后二次检查，防止多进程并发首次启动时覆盖彼此刚生成的证书。
            existing_fp = _existing_cert_valid(cert_path, key_path)
            if existing_fp is not None:
                get_logger().info(
                    "已加载主机 TLS 证书（SHA-256 指纹: %s）",
                    format_fingerprint(existing_fp),
                )
                return cert_path, key_path, existing_fp
            cert_pem, key_pem, fp = _generate_self_signed_cert()
            _write_atomic(key_path, key_pem, mode=0o600, restrict_to_current_user=True)
            _write_atomic(cert_path, cert_pem, mode=0o644)
            get_logger().info(
                "已生成并持久化主机 TLS 证书（SHA-256 指纹: %s）",
                format_fingerprint(fp),
            )
            return cert_path, key_path, fp
        finally:
            release_file_lock(lock_target, lock_fd)


def wrap_server_socket(
    sock: socket.socket,
    ctx: ssl.SSLContext,
    *,
    timeout: float = 10.0,
) -> ssl.SSLSocket:
    """将服务端已接入的 TCP 套接字包装为强制 TLS 服务端套接字并完成握手。"""
    prev_timeout = sock.gettimeout()
    try:
        sock.settimeout(timeout)
        ssl_sock = ctx.wrap_socket(sock, server_side=True, do_handshake_on_connect=True)
        ssl_sock.settimeout(prev_timeout)
        return ssl_sock
    except BaseException:
        try:
            sock.close()
        except OSError:
            pass
        raise


def wrap_client_socket(
    sock: socket.socket,
    *,
    expected_fp: str = "",
    timeout: float = 10.0,
    ctx: ssl.SSLContext | None = None,
) -> tuple[ssl.SSLSocket, str]:
    """将客户端 TCP 套接字包装为 TLS 1.3 并校验服务端证书 DER SHA-256 指纹。

    若 expected_fp 非空，则严格比对指纹，任何格式非法或不匹配均立即关闭连接并抛出 CertificatePinError。
    """
    norm_expected = ""
    if expected_fp:
        try:
            norm_expected = normalize_fingerprint(expected_fp)
        except ValueError as exc:
            try:
                sock.close()
            except OSError:
                pass
            raise CertificatePinError(
                "已固定证书指纹格式非法：%s" % exc,
                reason="invalid_pin",
                expected_fp=expected_fp.strip(),
            ) from None

    client_ctx = build_client_ssl_context() if ctx is None else ctx
    prev_timeout = sock.gettimeout()
    ssl_sock: ssl.SSLSocket | None = None
    try:
        sock.settimeout(timeout)
        ssl_sock = client_ctx.wrap_socket(sock, server_side=False, do_handshake_on_connect=True)
        der: Any = ssl_sock.getpeercert(binary_form=True)
        if not isinstance(der, (bytes, bytearray)) or not der:
            raise CertificatePinError(
                "服务端未提供 TLS 证书，已拒绝连接",
                reason="missing_cert",
                expected_fp=norm_expected,
            )
        peer_fp = cert_fingerprint_from_der(bytes(der))
        if norm_expected and not hmac.compare_digest(peer_fp, norm_expected):
            raise CertificatePinError(
                "主机证书指纹不匹配，已拒绝连接（期望 %s…，实际 %s…）"
                % (norm_expected[:16], peer_fp[:16]),
                reason="pin_mismatch",
                expected_fp=norm_expected,
                peer_fp=peer_fp,
            )
        ssl_sock.settimeout(prev_timeout)
        return ssl_sock, peer_fp
    except BaseException:
        target = ssl_sock if ssl_sock is not None else sock
        try:
            target.close()
        except OSError:
            pass
        raise
