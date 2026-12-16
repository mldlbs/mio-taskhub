# Release v0.9.1 发布与验证记录（2026-12-16）

## 1 发布信息

| 项 | 值 |
|---|---|
| 版本 | `0.9.1` |
| tag / commit | `v0.9.1` → `9642c88` |
| GitHub Release | https://github.com/mldlbs/mio-taskhub/releases/tag/v0.9.1 （id `484377150`） |
| 构建目录 | 独立 worktree `E:\work\code\agent-dev\mio-release-0.9.1`（`v0.9.1` tag，未包含主工作区并行未提交改动） |
| 构建命令 | `packaging/build.ps1 -NoStart` |
| 后续修复 | `7edd379 fix(release): 安装包资产从 dist 上传并跳过重复 payload` |

## 2 资产（GitHub digest 与本地 SHA256 一致）

| 资产 | 大小 | SHA256 |
|---|---:|---|
| `mio-taskhub-win64.zip` | 48,987,256 | `6ebd73202096e671f0d6b833432575a673278b546bd0d08122b3c69364e5dadb` |
| `mio-taskhub-setup.exe` | 59,789,301 | `dc2838297ebb9fc97c694e414fac090d86407c518e71037adb5e8ac5b25f4da7` |
| `latest.json` | 1,061 | `9df6938dfbb790ae466f584d2eb6a2fb20161867368394e56ed1faac23371bd1` |
| `latest.json.sig` | 90 | `fc3e59155d83c26801ff20afcff72d4a719cad8cda3c89d83d7d0280a5edc6a4` |

`TaskHub.exe`（打包产物）：`8bc35c1ae265947984373ce4b2bb11f883f3a713cb49161c75077bdc0f8010e4`。

## 3 验证

| 检查 | 结果 |
|---|---|
| PyInstaller 源路径 | `build/mio-taskhub-v3/Analysis-00.toc` 指向 `mio-release-0.9.1` worktree |
| 构建脚本依赖检查 | PIL、web/dist、TaskHub.exe 均通过；安装包 bundle 校验通过 |
| 隔离启动新 exe（临时 DB、端口 48791，`--worker`） | `/healthz` 200；`/openapi.json` info.version=`0.9.1`；`/api/v1/tasks` 200 |
| 清单签名 | 下载 `latest.json` + `latest.json.sig`，用内置公钥验签通过 |
| 更新客户端（GitHubReleaseSource） | 经代理拉取并验签成功：version `0.9.1`、sha256 `6ebd...`、size 48,987,256 |
| 新 exe 更新检查（端口 48792，`MIO_UPDATE_USE_PROXY=1`） | `state=up_to_date`，`current=0.9.1`，`latest=0.9.1`，`weak_verify=false`，无 error |
| 发布资产下载可达 | `mio-taskhub-setup.exe` 302→200，Content-Length 59,789,301 |
| 生产 hub 未受影响 | `E:\Program Files\TaskHub\hub\TaskHub.exe` PID 18276 仍运行，`/healthz` 200 |

## 4 备注

- 首次执行 `release.ps1` 时安装包资产被跳过（旧脚本 `Join-Path $root $rel` 漏了 `dist`）；已修复 `release.ps1` 并新增回归测试，随后把 `mio-taskhub-setup.exe` 补传到已有 Release；四个资产哈希均已核对。
- 生产安装目录未自动升级，仍为旧版 `0.9.0`；新 exe 与签名清单已在 Release 可供更新/手动安装。
- 本机直连 `github.com` 超时，验证时通过 `HTTP(S)_PROXY=http://127.0.0.1:7990` + `MIO_UPDATE_USE_PROXY=1` 走代理；客户端默认仍保持直连（`_direct_opener`）。
- 主工作区其他人的未提交改动未触碰；`README.md` 版本行仍为 v0.9.0（因工作区并行改动未纳入提交）。
