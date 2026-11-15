# CoopPeek 代码签名脚本（仅 CA 证书）
# 用法：
#   # 1) 未配置证书：直接跳过签名（产物为未签名状态），退出码 0
#   powershell -ExecutionPolicy Bypass -File sign_exe.ps1
#
#   # 2) 用 CA 签发的代码签名证书签名
#   $env:TEAMVIEW_PFX = "C:\path\to\codesign.pfx"
#   $env:TEAMVIEW_PWD = "pfx-password"
#   powershell -ExecutionPolicy Bypass -File sign_exe.ps1
#
#   # 3) 正式发布（对外分发）：必须提供 CA 证书，缺失即失败
#   powershell -ExecutionPolicy Bypass -File sign_exe.ps1 -Release
#
# 设计取舍（2026-11-12）：**彻底移除自签证书**。
# 自签证书只让本机验签通过，在别人机器上仍是「未知发布者」，对杀软/反作弊白名单
# 没有任何帮助；而它会静默往 certs\ 导出一个口令硬编码的 pfx，看起来像"已经签名"，
# 反而掩盖了「产物其实没被信任」这个事实。现在只有一条路：有 CA 证书就签，没有就不签，
# 并把结论明确打出来。这样打包脚本调用它永远不会被一个"假成功"骗过去。
#
# dist-012（2026-09-20）：待签清单里**点名**的文件不存在即算失败（exit 1），不再静默跳过；
# 只有通配条目（默认清单里的 dist\CoopPeek-Setup-*.exe，安装包还没打时本就可以没有）
# 才记"跳过"，且 -Release 下连通配未匹配也算失败——避免未签名产物带着 exit 0 出门。

[CmdletBinding()]
param(
    # 第 131 条：打包形态改为 onedir，两个 exe 分别位于 dist\cooppeek-host\ 与 dist\cooppeek-viewer\
    # dist-012（2026-09-20）：安装包条目改为通配。旧实现写死 'dist\CoopPeek-Setup-1.4.0.exe'，
    # 版本 bump 时只要漏改这一行，文件不存在就只记一次"跳过"、脚本仍 exit 0。
    # 通配后文件名随 installer.iss 的 OutputBaseFilename 走。
    [string[]]$Files = @(
        'dist\cooppeek-host\cooppeek-host.exe',
        'dist\cooppeek-viewer\cooppeek-viewer.exe',
        'dist\CoopPeek-Setup-*.exe'
    ),
    [string]$PfxPath = $env:TEAMVIEW_PFX,
    [string]$PfxPassword = $env:TEAMVIEW_PWD,
    [string]$TimestampServer = 'http://timestamp.digicert.com',
    [switch]$SkipTimestamp,
    [switch]$Force,
    # 对外发布模式：必须是 CA 签发的证书，缺失即失败
    [switch]$Release
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

function Get-CodeSigningCert {
    # 返回可用于签名的证书；无可签证书时返回 $null（调用方据此跳过签名）。
    #
    # -Release 下没有证书是**错误**：对外分发的产物必须签名，这里不回退到任何
    # 本地自签路径（自签已移除，回退无所可回）。
    if (-not $PfxPath) {
        if ($Release) {
            throw @"
-Release 模式需要 CA 签发的代码签名证书（OV/EV）。
请先设置 TEAMVIEW_PFX / TEAMVIEW_PWD 指向证书。
（自签证书已从本脚本移除：它只在本机有效，对外分发时与未签名没有区别。）
"@
        }
        return $null
    }

    if (-not (Test-Path $PfxPath)) {
        throw "TEAMVIEW_PFX 指向的证书不存在: $PfxPath"
    }
    Write-Step "从 PFX 导入证书: $PfxPath"
    $secure = if ($PfxPassword) { ConvertTo-SecureString $PfxPassword -AsPlainText -Force } else { New-Object System.Security.SecureString }
    $certs = Import-PfxCertificate -FilePath $PfxPath -CertStoreLocation Cert:\CurrentUser\My -Password $secure
    return @($certs)[0]
}

function Invoke-SignOne([string]$path, $cert) {
    if (-not (Test-Path $path)) {
        # dist-012（2026-09-20）：待签文件不存在**必须算失败**。旧实现只打一行 [跳过] 并
        # 返回 $null，主流程记 skip++ 而不计 fail，脚本最后仍以 exit 0 收尾——未签名的对外
        # 产物会带着"成功"退出码出门（版本 bump 漏改清单时正是这条路径）。
        # "产物本就可以还没有"的情形（尚未打安装包）已由主流程的通配条目单独处理，
        # 走到这里的都是调用方点名要签的文件。
        throw "待签文件不存在: $path"
    }

    $current = Get-AuthenticodeSignature -FilePath $path
    if (-not $Force -and $current.Status -eq 'Valid' -and $current.SignerCertificate -and
        $current.SignerCertificate.Thumbprint -eq $cert.Thumbprint) {
        Write-Host "    [已是有效签名，跳过] $path"
        return $true
    }

    $splat = @{
        FilePath         = $path
        Certificate      = $cert
        HashAlgorithm    = 'SHA256'
        ErrorAction      = 'Stop'
    }
    if (-not $SkipTimestamp -and $TimestampServer) {
        $splat['TimestampServer'] = $TimestampServer
    }

    Write-Step "签名 $path"
    # 2026-11-12：旧实现的 `if ($cert.Subject -eq $cert.Issuer) { $okStatuses += 'UnknownError' }`
    # 是为自签开的后门。自签已移除，**任何证书**出现 UnknownError 都必须判失败——
    # 它意味着时间戳服务不可达、CRL/OCSP 拉不到，或签名块与文件哈希不符。
    # 把非 Valid 当成功，等于让验不过的签名带着 exit 0 出门。
    $okStatuses = @('Valid')
    $result = Set-AuthenticodeSignature @splat
    if ($result.Status -in $okStatuses) {
        Write-Host "    Status=$($result.Status)  $($result.StatusMessage)"
    } elseif ($result.Status -eq 'NotSigned') {
        throw "签名失败（仍为 NotSigned）: $($result.StatusMessage)"
    } else {
        Write-Host "    Status=$($result.Status)  $($result.StatusMessage)" -ForegroundColor Yellow
    }

    # 第 132 条（2026-09-11）：签名后必须**复核文件本身**，不能只看 Set-AuthenticodeSignature
    # 的返回值。实测在 140MB 的安装包上带时间戳签名会得到 HashMismatch——签名块已写入，
    # 但文件哈希与签名不符，而调用方按返回状态判为成功、静默收尾；用户拿到的是验签失败、
    # 甚至会被 SmartScreen/杀软拦下的安装包。这里复核一次，失败则去掉时间戳重试。
    $verify = Get-AuthenticodeSignature -FilePath $path
    if ($verify.Status -ne 'Valid' -and $splat.ContainsKey('TimestampServer')) {
        Write-Host "    复核结果为 $($verify.Status)，改为不带时间戳重签…" -ForegroundColor Yellow
        $splat.Remove('TimestampServer')
        Set-AuthenticodeSignature @splat | Out-Null
        $verify = Get-AuthenticodeSignature -FilePath $path
    }
    if ($verify.Status -eq 'NotSigned') {
        throw "签名复核失败（仍为 NotSigned）: $($verify.StatusMessage)"
    }
    if ($verify.Status -in $okStatuses) {
        Write-Host "    复核 Status=$($verify.Status)  $($verify.StatusMessage)"
        return $true
    }
    Write-Host "    复核 Status=$($verify.Status)  $($verify.StatusMessage)" -ForegroundColor Red
    return $false
}

# ---------- main ----------
$cert = Get-CodeSigningCert

if ($null -eq $cert) {
    # 无证书：明确跳过，退出码必须为 0——build_exe.bat / build_installer.bat 都用
    # `if errorlevel 1` 判失败，返回非 0 会直接中断整条打包链。跳过不等于失败。
    Write-Host ""
    Write-Host "未配置代码签名证书（TEAMVIEW_PFX），跳过代码签名。" -ForegroundColor Yellow
    Write-Host "  产物为**未签名**状态：本机运行无影响；对外分发时用户会看到「未知发布者」。" -ForegroundColor Yellow
    Write-Host '  需要签名时：$env:TEAMVIEW_PFX="codesign.pfx"; $env:TEAMVIEW_PWD="***"; .\sign_exe.ps1' -ForegroundColor Yellow
    exit 0
}

Write-Host ""
Write-Host "签名主体：$($cert.Subject)" -ForegroundColor Green

$ok = 0
$fail = 0
$skip = 0
foreach ($f in $Files) {
    # dist-012：条目分两类——
    #   含通配符（如 dist\CoopPeek-Setup-*.exe）：产物"本就可以还没构建"，展开后逐个签；
    #     一条都没匹配上才算跳过。-Release 是对外发布，没匹配到安装包直接判失败。
    #   显式路径（含调用方 -Files 传进来的）：不存在就是失败，见 Invoke-SignOne。
    if ($f -match '[\*\?]') {
        $hits = @(Get-ChildItem -Path (Join-Path $root $f) -ErrorAction SilentlyContinue |
                  Sort-Object LastWriteTime -Descending)
        if ($hits.Count -eq 0) {
            if ($Release) {
                Write-Host "    [错误] -Release 模式下通配条目未匹配到任何文件: $f" -ForegroundColor Red
                $fail++
            } else {
                Write-Host "    [跳过] 通配未匹配到文件（该产物尚未构建）: $f" -ForegroundColor Yellow
                $skip++
            }
            continue
        }
        if ($hits.Count -gt 1) {
            Write-Host "    提示: $f 匹配到 $($hits.Count) 个文件，全部签名" -ForegroundColor Yellow
        }
        $targets = @($hits | ForEach-Object { $_.FullName })
    } else {
        $targets = @(Join-Path $root $f)
    }
    foreach ($full in $targets) {
        try {
            $r = Invoke-SignOne $full $cert
            if ($null -eq $r) { $skip++ }
            elseif ($r) { $ok++ }
            else { $fail++ }
        } catch {
            Write-Host "    [错误] $_" -ForegroundColor Red
            $fail++
        }
    }
}

Write-Host ""
Write-Host "签名完成: 成功 $ok / 失败 $fail / 跳过（通配未匹配）$skip" -ForegroundColor Green
Get-ChildItem -Path $Files -ErrorAction SilentlyContinue | ForEach-Object {
    $sig = Get-AuthenticodeSignature $_.FullName
    Write-Host ("  {0,-40} {1}" -f $_.Name, $sig.Status)
}

if ($fail -gt 0) { exit 1 }
exit 0
