# YTavern 更新包协议 v1

「设置 → 系统 → 关于」读取安装目录中 `assets_manifest.json` 的 `tag` 和 `release_repo`。
两项自动功能默认关闭。占位仓库不能检查或下载。已安装版本和目标版本须属于同一个正式绑定的 GitHub 仓库。
外部角色包的仓库信息只供展示，框架更新器不从角色仓库安装代码。

## 发布者操作

1. 使用本次构建的网页和发行资产工具生成配套的 `frontend_dist.zip`、资产清单与版本标签。确认网页资产的文件列表和 SHA256 已同步。
2. 用正式的 `owner/repository` 替换示例仓库名。将通用框架导出到新目录，保留同级的 `.audit.json`。构建脚本会复核导出的体积、隐私和运行门禁结果，再按审计报告中的文件名与摘要取源码。请勿修改导出目录或跳过测试。
3. 使用以下命令生成两个附件。命令在维护仓库根目录运行，输出目录须为新目录。

```powershell
$core = '.\.venv\Scripts\python.exe'
$framework = Join-Path ([IO.Path]::GetTempPath()) ('YTavern-framework-' + [guid]::NewGuid().ToString('N'))
& $core -B tools/export_framework_repo.py --output $framework --release-repo example/framework
& $core -B tools/build_update_package.py --source $framework --web-zip release-assets/frontend_dist.zip --output ($framework + '-attachments')
```

4. 在同一条 GitHub Release 上传 `ytavern-update.json` 和 `ytavern-update.zip`，标签与资产清单逐字一致。发布预览版本时请同时标记预发布。请在发布说明中写明迁移步骤。需要升级依赖或大版本时，引导用户手动安装。

SHA256 用于核对下载内容是否与发行者上传的清单一致。安全性依赖发行仓库、账号和发布流程。如果同一发行渠道的清单和压缩包均被替换，仅靠摘要无法验证作者身份。审计报告含本地路径，请勿作为附件发布。

## 附件格式与兼容规则

`ytavern-update.json` 是 UTF-8 JSON 对象，最多 256 KiB。

| 字段 | 内容 |
| --- | --- |
| `format` | 整数 `1` |
| `release_repo` | GitHub 仓库名，例如 `example/framework` |
| `tag` | 三段语义版本，可带 `v` 前缀，例如 `v0.2.0-beta.3` |
| `sha256` | 整个 ZIP 文件的 64 位小写十六进制 SHA256 |
| `requirements` | 相对路径到文件原始字节 SHA256 的映射，包含根目录及 `tools/voice/` 的所有 `requirements-*.txt` |

ZIP 使用项目根目录的相对路径、正斜杠、普通文件和 Store 或 Deflate 压缩。最多 32 MiB、4096 个文件，展开后合计不超过 64 MiB。禁止目录条目、链接、设备名、重复名称、加密条目和大小写冲突。依赖文件只用于比对，增删、内容或换行变化均转手动更新。

安装端以当前版本 `backend/services/update_package.py` 的白名单为准。允许的内容包括框架 Python 模块、网页源码和构建资源、明确列出的启动与运行脚本、发行清单。必须含 `backend/main.py`、`frontend/package.json`、`assets_manifest.json`、所有依赖文件和发行清单列明的全部网页文件。若已有网页安装记录，安装端会自行同步该记录，压缩包不得指定记录路径。

只有同一主版本内向上升级才允许自动安装。程序拒绝降级、缺少原角色发行索引的清单，以及任何通向链接或个人资料目录的替换路径。程序不覆盖受保护的舞台与触摸源码，不安装角色包、模型或依赖，不改 `data/`、`user_data/`、`.venv/`、`.runtime/voice/` 或本地密钥。需要替换这些范围之外的文件、删除旧模块或引入新文件类型时，发布者应提供手动迁移说明。

## 重启、回滚与诊断

下载和检查状态保存在 `.runtime/updates/`。下载后先验证归属、版本、依赖、ZIP 摘要和目标路径。校验失败不会进入重启步骤。
用户在本机确认重启后，服务先做数据库热备。独立辅助进程在旧服务退出前预载当前安装的标准库校验代码，等待旧服务退出释放文件锁，再次核对待安装包。

更新器在安装目录的同一磁盘保留旧文件副本，再逐个原子替换，最后切换发行清单。新后端在原端口启动，辅助进程通过本机健康接口核对实例。若替换或健康检查失败，按逆序恢复旧文件并删除本次新建的文件，再尝试启动旧版。更新失败原因会写入本机状态。

若文件持续被占用导致回滚不完整，请先解除占用，按错误信息定位安装目录下的 `.ytavern-update-*/backup/`，按原相对路径恢复旧文件后再启动。每个文件单独替换，整次更新无法保证意外断电后的自动恢复。遇到断电请先保留备份目录、核对版本及文件完整性。
