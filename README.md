# 论文登记台 PaperDesk

用于团队登记和跟踪论文调研。成员通过 Windows 客户端打开网页并确认工号，可以查看、登记和编辑论文，记录阅读状态和重要性，并添加成果链接或附件。分类管理员通过独立的登录入口维护调研方向和子模块。

## 目录

| 目录 | 内容 |
| --- | --- |
| [论文登记台_部署端](论文登记台_部署端/) | 部署、备份与维护脚本，以及 Python 服务端和网页源码 |
| [论文登记台_用户使用](论文登记台_用户使用/) | 普通成员 Windows 启动器 |
| [PaperDesk-Admin](PaperDesk-Admin/) | 分类管理员 Windows 启动器与使用说明 |

## 部署

1. 在管理员 Windows 电脑上准备 Windows PowerShell 5.1 和 OpenSSH 客户端。Linux 服务器需要 systemd、Python 3.9 或更新版本、OpenSSH 和 OpenSSL，部署账号需要 root 或可用的 `sudo -n`。部署向导通过 SSH 连接服务器，默认安装到 `/home/Paper_Registration`。
2. 将部署端的 `site.example.json` 复制为同目录的 `site.json`。填写服务器地址、SSH 端口和管理员账号，按需设置客户端输出目录。升级时使用原站点的部署配置。
3. 双击 `Deploy.cmd`，按终端提示核对 SSH 主机指纹并完成认证。出现 `PAPERDESK_DEPLOY_OK` 后，查看成员访问和 Windows 备份的核验结果。已有站点可以通过 `维护\重新生成客户端.cmd` 重新导出成员包。
4. 新站点可以从空数据库开始。如需导入原交付包自带的历史论文，先将同版本的 `previous-papers.sqlite3` 放到 `program/wizard/native/seed/`，部署时会核对快照摘要。若已有安装，按部署向导的检查结果操作。

详细操作见[部署端使用说明](论文登记台_部署端/使用说明.md)。

## 成员与分类管理员

管理员运行部署向导后，可在配置的 `outputDir` 找到 `client-paperdesk-members-*.zip`。成员连接内网或 VPN，解压获准分发的成员包，双击 `Open-PaperDesk.cmd`，在浏览器中确认本人真实工号。工号由本人确认。

如需使用 EXE，从同一站点生成的成员包取出 `client.json` 和 `member-access.key`，与对应的启动器放在同一目录。使用 `PaperDesk.exe` 进入成员页，或使用 `PaperDeskAdmin.exe` 进入分类管理登录页。分类管理员在网页输入管理员账号和密码。含访问凭据的客户端 ZIP 仅在获准成员之间分发。

## 备份与维护

- 服务器使用 `paperdesk-native-backup.timer`，以北京时间每天 02:15 生成 SQLite 快照与 Excel 文件。默认备份目录为 `/home/Paper_Registration/backups`。SQLite 快照包含附件数据。
- Windows 备份任务在管理员登录时触发，并每小时检查同步。同步通过管理员授权的 SSH 凭据运行。当前部署向导的默认本机目录为 `D:\00Document\07论文\服务器论文数据备份`。
- 通过 `systemctl status paperdesk-native.service` 和 `systemctl list-timers paperdesk-native-backup.timer` 查看服务与定时任务。管理员可以通过 `维护\Uninstall.cmd` 卸载服务。服务器会保留论文、附件和配置。

仓库中的部署配置使用示例地址。生产配置、SSH 私钥、数据库和包含访问凭据的客户端成品包均由管理员在站点交付时保管。
