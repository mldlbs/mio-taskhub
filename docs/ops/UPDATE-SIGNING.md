# 更新清单签名与诊断包（2026-12-16）

## 更新清单签名

- 算法：Ed25519。
- 公钥：内置在 `mio_taskhub/update/signing.py::DEFAULT_PUBLIC_KEY_B64`。
- 私钥：仓库外，默认 `~/.mio_taskhub/update-signing.key`（base64 32 字节 seed，0600）。
- 签名文件：`latest.json.sig`（base64 一行），与 `latest.json`、zip 一起上传 Release。

发布流程（`packaging/release.ps1`）：

1. 生成 `dist/latest.json`；
2. 调用 `scripts/sign_update_manifest.py --manifest dist/latest.json --key <key>`；
3. 上传 `mio-taskhub-win64.zip`、`latest.json`、`latest.json.sig`；
4. 缺少私钥时发布脚本直接失败，不生成未签名清单。

客户端（`mio_taskhub/update/source.py`）：

- 读取 `MIO_UPDATE_PUBLIC_KEY`（未设置时用内置公钥；设为空字符串可临时关闭校验，仅用于测试/旧版兼容）；
- 下载 `latest.json` 后必须下载并验证 `latest.json.sig`；
- CDN 失败回退 GitHub API 时，必须找到 Release 里的 `latest.json` + `latest.json.sig` 并验证；找不到则拒绝更新；
- `manifest_from_dict` 的 SHA256/size 校验继续保留，形成“清单签名 + 资产哈希”双重校验。

密钥轮换：`scripts/update_signing_keypair.py --key <path> [--force]` 生成新私钥并打印公钥；更新内置公钥并发布包含新公钥的新版本后，再切换签名。旧客户端会拒绝新密钥签名的清单，需保留过渡版本或引导手动升级。

## 诊断包

```bash
python scripts/collect_diagnostics.py --out diagnostics.json
```

内容：版本/Python/平台、数据库计数与完整性、白名单环境变量、日志尾部（全部脱敏）。

脱敏规则：

- 键名含 token/secret/password/authorization/cookie/api_key/credential/private_key/signing → `***`；
- 值中的 Bearer、`sk-*`、`ghp_*`/`gho_*`/`ghs_*`、`github_pat_*`、32+ 字符长串 → `***`；
- 当前进程环境里的 `MIO_TASKHUB_TOKEN`、`MIO_APPROVAL_SECRET`、`MIO_UPDATE_SIGNING_KEY_FILE` 值出现即替换；
- 不导出任务标题/描述/文档正文。
