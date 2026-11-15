# -*- coding: utf-8 -*-
"""一键接入：把"手工填五个字段"变成"粘贴一段文本"（v2.0 · P0）。

## 要解决什么

队友要用上 CoopPeek，今天要走完六步：**装包 → 知道公网地址 → 观看端新建频道填
地址 → 注册账号 → 点"共享本机屏幕" → 在源列表里找到他**。`docs/faq.md` 里"连不上"
一类占了 6 行，全在这条链上。前面几轮修的（A0 双栈回环、公网自检、可点的下载入口）
都是这条链上的**补丁**，链本身一点没变短。

本模块处理链上最容易出错的一段：**把 frpc 的配置文本变成能用的地址与凭据**。

## 三种输入，同一个解析入口

| 输入 | 例子 | 用途 |
|---|---|---|
| **frpc 配置原文** | 樱花控制台下载的 `frpc.ini` | 共享端：自动填 token / 隧道 ID / 公网地址 |
| **邀请码** | `TV2:eyJhIjoi...` | 观看端：一粘贴就建好频道 |
| **裸地址** | `192.168.1.100:5700` | 观看端：现有向导已经在做这件事 |

## 边界（为什么单独一个模块）

- **纯函数**：只做"文本 → 结构"，不碰配置、不碰 Tk、不碰网络。
  两端（host 的 frpc 卡片 / viewer 的向导）各自调用，UI 逻辑不重复。
- **`common.py` 已经是 1841 行的协议/配置杂物间**，再塞文本解析会让它更难读。
- 无副作用 → 可独立单测，不必起 socket、不必碰磁盘。

## 安全

frpc 配置里含 **token**（等于隧道凭据）。本模块**只解析、不落盘、不外发**；
调用方（共享端 UI）自行决定是否写进 `config.json`——那是本项目既有的口径
（`config.json` 已被 `.gitignore` 挡住，且本来就是 frp token 的存放处）。
"""

import base64
import binascii
import json
import re

from common import APP_NAME_EN, parse_addr

#: 邀请码前缀：一眼可辨、剪贴板里不会与地址混淆。
INVITE_PREFIX = "TV2:"

#: 邀请码里允许出现的字符（base64url：`-` `_` 代替 `+` `/`，去掉 `=` 填充）。
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class InviteError(ValueError):
    """解析失败。消息是**给用户看**的（直接显示在 UI 上），因此要说人话。"""


def _clean(text):
    """去掉首尾空白与常见的不可见字符（BOM、全角空格、零宽字符）。

    为什么需要：从记事本/网页复制过来的配置文本常带 BOM 或零宽字符，
    直接 `split("=")` 会让 key 多出看不见的尾巴，解析静默失败——
    而"粘贴了却什么都没发生"是最难排查的一类故障。
    """
    if not isinstance(text, str):
        return ""
    return text.replace("﻿", "").replace("", "").strip()


def _parse_ini(text):
    """把 ini 文本解析成 {section: {key: value}}。

    只支持 ini 的基本形态：`[section]`、`key = value`、`#`/`;` 注释。
    frpc 的配置就是这个形态，不需要完整的 configparser——引号包裹、续行、
    嵌套 section 这些花招对 frpc 都不适用。

    重复的 key 以后出现的为准（与 configparser 的默认行为一致）。
    """
    sections = {}
    current = None
    for raw in _clean(text).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, {})
            continue
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        # 去掉一层成对引号（frpc 的 token 常带引号）
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if current is None:
            current = ""
        sections.setdefault(current, {})[key] = val
    return sections


def parse_frpc_config(text):
    """解析 frpc 配置文本 → 隧道参数字典。

    返回：
        {"token": str,        # 访问密钥（可能为空）
         "tunnel_ids": str,   # 隧道 ID（可能为空）
         "local_port": int,   # 隧道本地端口（默认 5700）
         "remote_port": int,  # 隧道远端端口（0 = 未找到）
         "server_addr": str,  # frp 服务端地址（空 = 未找到）
         "public_addr": str}  # 推出的公网地址（空 = 推不出）

    判据说明：
    - **token** 取 `auth.token` 或顶层的 `token`（两种写法都见过）。
    - **隧道 ID**：frpc 的 `[[proxies]]` 段里可能有多条隧道；这里取**第一条**
      （名字通常是 `ssh` / `cooppeek` 之类），并优先取 `name` 字段。
      推不出就留空——调用方可以手填。
    - **本地端口**：`local_port`（默认 5700 = 本项目共享端默认端口）。
    - **远端端口**：`remote_port`。
    - **公网地址**：`server_addr:remote_port`——**只有两者都有才推得出来**。
      推不出来时返回空串（不猜），由 UI 如实告诉用户"这段配置里没有远端端口，
      请手动填公网地址"。

    **不抛异常**：任何字段缺失都只是留空——粘贴一段不完整的配置不该让程序崩，
    也不该让用户看到栈回溯。真的什么都没解析出来时才抛 `InviteError`。
    """
    sections = _parse_ini(text)
    if not sections:
        raise InviteError("这段文本里没有识别到配置（需要形如 key = value 的行）")

    # 取值助手：先看指定 section，再看任意 section（frpc 配置的段名不统一）
    def _lookup(*names):
        for sec in sections.values():
            for name in names:
                if name in sec and sec[name]:
                    return sec[name]
        return ""

    out = {
        "token": _lookup("token"),
        "tunnel_ids": _lookup("name", "tunnel_id", "tunnel"),
        "local_port": 5700,
        "remote_port": 0,
        "server_addr": _lookup("server_addr", "server"),
        "public_addr": "",
    }

    # 端口：正整数才认
    for key, target in (("local_port", "local_port"), ("remote_port", "remote_port")):
        raw = _lookup(key)
        if raw:
            try:
                port = int(raw)
            except ValueError:
                port = 0
            if 0 < port < 65536:
                out[target] = port
            elif target == "local_port":
                out[target] = 5700

    # 公网地址：server_addr + remote_port 都有才推得出来
    server = out["server_addr"]
    remote = out["remote_port"]
    if server and remote:
        # server_addr 可能自带端口（"node.example.com:7000"）——只取主机部分
        host = server
        if host.startswith("["):                 # [v6]:port
            end = host.find("]")
            if end > 0:
                host = host[1:end]
        elif host.count(":") == 1:
            host = host.split(":", 1)[0]
        if host:
            out["public_addr"] = "%s:%d" % (host, remote)
            # IPv6 主机必须带方括号——"[::1]:20001" 才能被 parse_addr 正确解析。
            # 不带的话 "::1:20001" 会被按 net-028 的规则拆成主机 "::1" + 端口 20001
            # （碰巧也对），但 "2001:db8::1:20001" 这种会被整串当主机名，
            # 解析出错的地址——**回连必然失败且日志看不出原因**。
            if ":" in out["public_addr"].rsplit(":", 1)[0]:
                out["public_addr"] = "[%s]:%d" % (host, remote)

    if not any((out["token"], out["tunnel_ids"], out["public_addr"],
                out["remote_port"])):
        raise InviteError(
            "这段文本里没找到可用的隧道信息（需要 token / 隧道名 / 远端端口之一）")
    return out


def _format_addr(host, port):
    """把 (host, port) 拼回 "host:port"；IPv6 主机必须带方括号。

    `parse_addr("[::1]:5700")` 返回的是 `("::1", 5700)`（**不带**方括号），
    直接拼回去会得到 "::1:5700" —— 按 net-028 的规则这会被解析成主机 "::1" +
    端口 5700（碰巧对），但 "2001:db8::1:5700" 会被**整串当主机名**，
    解析出错的地址——回连必然失败且日志看不出原因。方括号是 IPv6 带端口的
    唯一无歧义写法，必须补回去。
    """
    if ":" in host and not host.startswith("["):
        return "[%s]:%d" % (host, port)
    return "%s:%d" % (host, port)


def make_invite(addr, room_name="", display_name=""):
    """生成邀请码：`TV2:<base64url(json)>`。

    观看端粘贴它即建好频道（地址 + 房间名 + 显示名）。
    base64url 去掉 `=` 填充——剪贴板里多几个 `=` 只会让人以为粘贴错了。

    **必须带显式端口**：`parse_addr` 对无端口的输入会补默认端口 5700，
    于是"1.2.3.4"会被做成"1.2.3.4:5700"的邀请码——而公网地址的端口通常是
    隧道远端端口（几百到几万），补成 5700 的邀请码**必然连不上**，且用户
    看不出原因（邀请码看起来完全正常）。宁可这里报错，也不发一个坏邀请码。
    """
    s = (addr or "").strip()
    if not _has_explicit_port(s):
        raise InviteError("地址无效：必须写成 主机:端口（不能省略端口号）")
    try:
        host, port = parse_addr(s)
    except ValueError as e:
        raise InviteError("地址无效：%s" % e) from None
    payload = {"a": _format_addr(host, port)}
    if room_name:
        payload["r"] = str(room_name)[:64]
    if display_name:
        payload["n"] = str(display_name)[:64]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    b64 = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
    return INVITE_PREFIX + b64.rstrip("=")


def parse_invite(text):
    """解析邀请码 → {"addr": str, "room_name": str, "display_name": str}。

    失败抛 `InviteError`（消息给用户看）。
    """
    s = _clean(text)
    if not s:
        raise InviteError("邀请码是空的")
    if not s.startswith(INVITE_PREFIX):
        raise InviteError("这不是 %s 邀请码（应以 %s 开头）" % (APP_NAME_EN, INVITE_PREFIX))
    body = s[len(INVITE_PREFIX):].strip()
    if not body:
        raise InviteError("邀请码内容是空的")
    # 补回 base64 填充（生成时去掉了 `=`，粘贴过程可能被截断）
    pad = (-len(body)) % 4
    try:
        raw = base64.urlsafe_b64decode(body + ("=" * pad))
    except (binascii.Error, ValueError):
        raise InviteError("邀请码已损坏（不是合法的编码）") from None
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise InviteError("邀请码已损坏（内容不是合法数据）") from None
    if not isinstance(payload, dict):
        raise InviteError("邀请码已损坏（内容格式不对）")
    addr = payload.get("a")
    if not isinstance(addr, str) or not addr.strip():
        raise InviteError("邀请码里没有地址")
    # 必须带**显式端口**：`parse_addr` 对无端口的输入会补默认端口 5700 并正常
    # 返回，于是被损坏的邀请码（地址部分被截断）会被当成合法地址——
    # 用户看到的是"连不上"而不是"邀请码已损坏"。`make_invite` 写出的地址
    # 一定带端口，所以这一条不会误伤正常邀请码。
    if not _has_explicit_port(addr):
        raise InviteError("邀请码里的地址无效（缺少端口号）")
    try:
        host, _port = parse_addr(addr)
    except ValueError as e:
        raise InviteError("邀请码里的地址无效：%s" % e) from None
    if not host.strip():
        raise InviteError("邀请码里的地址无效（缺少主机）")
    room = payload.get("r")
    name = payload.get("n")
    return {
        "addr": addr.strip(),
        "room_name": room if isinstance(room, str) else "",
        "display_name": name if isinstance(name, str) else "",
    }


def parse_any(text):
    """**统一入口**：按内容自动判断输入类型，返回结构化结果。

    返回 {"kind": "invite"|"frpc"|"addr", ...}：

    - `invite`：`{"kind", "addr", "room_name", "display_name"}`
    - `frpc`：`{"kind", "token", "tunnel_ids", "local_port", "remote_port",
      "server_addr", "public_addr"}`
    - `addr`：`{"kind", "addr"}`（裸地址，现有向导已经在做这件事）

    判别顺序：**邀请码 → frpc 配置 → 裸地址**。
    裸地址放最后，因为它几乎匹配任何含 `:` 的文本——放前面会把 frpc 配置
    误判成地址（"server_addr = node:7000" 会被当成 host:port）。
    """
    s = _clean(text)
    if not s:
        raise InviteError("内容是空的")
    if s.startswith(INVITE_PREFIX):
        out = parse_invite(s)
        out["kind"] = "invite"
        return out
    # frpc 配置的特征：有 `[section]` 或含 `token`/`remote_port` 这类键
    if "[" in s and "]" in s and "=" in s:
        out = parse_frpc_config(s)
        out["kind"] = "frpc"
        return out
    if "=" in s and ("token" in s.lower() or "remote_port" in s.lower()):
        out = parse_frpc_config(s)
        out["kind"] = "frpc"
        return out
    # 裸地址：必须**含端口**才算地址。
    # `parse_addr("hello")` 会返回 ("hello", 5700)（默认端口），把任意单词都
    # 当成合法主机名——于是 "hello world" 会被当成一个"主机名 hello 的频道"，
    # 而真实情况是用户粘贴错了。判别口径：必须能解析出**显式的端口**。
    if _has_explicit_port(s):
        try:
            host, port = parse_addr(s)
        except ValueError as e:
            raise InviteError("地址无效：%s" % e) from None
        return {"kind": "addr", "addr": _format_addr(host, port)}
    raise InviteError(
        "无法识别这段内容：既不是邀请码，也不是 frpc 配置，"
        "也不像 host:port 形式的地址（缺端口号）")


def _has_explicit_port(text):
    """文本里是否带了**显式端口**（"host:port" 形态）。

    为什么不能直接问 `parse_addr`：它对没有端口的输入会**补默认端口 5700**
    并正常返回——于是任意单词都被当成合法主机名。粘贴进来的东西必须先过
    这一关，否则用户粘错时看到的是"连不上"而不是"这不是地址"。
    """
    s = text.strip()
    if not s or " " in s or "\t" in s or "\n" in s:
        return False
    if s.startswith("["):                       # [v6]:port
        end = s.find("]")
        return end > 0 and s[end + 1:].startswith(":") and s[end + 2:].strip().isdigit()
    if s.count(":") == 1:                      # host:port
        port = s.rsplit(":", 1)[1].strip()
        return port.isdigit() and 0 < int(port) < 65536
    if s.count(":") >= 2:                      # 裸 IPv6 + 端口（net-028 形态）
        head, _, tail = s.rpartition(":")
        return tail.isdigit() and 0 < int(tail) < 65536 and " " not in head
    return False
