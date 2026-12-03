

<img width="1920" height="1080" alt="shot-1" src="https://github.com/user-attachments/assets/1eb38f17-ea08-4422-a231-1333d310b470" />

<img width="1920" height="1080" alt="shot" src="https://github.com/user-attachments/assets/aabb70cd-dab2-4188-aa91-54635e5dff42" />

---

**Mole CLI + 本地 Web 面板 · macOS 离线安装包（免 Homebrew）**

把 [Mole](https://github.com/tw93/Mole) 的磁盘清理能力与一套本地 Web 面板打包在一起，解压即可安装使用；面板额外集成了基于 AppleSMC 的风扇查看与转速控制。

> Mole CLI + local Web panel, shipped as an offline bundle for macOS — no Homebrew required. The panel adds AppleSMC-based fan monitoring and manual fan-speed control on top of Mole's clean / optimize / uninstall / status capabilities.

---

## 特性

| 能力 | 说明 |
|---|---|
| **零依赖安装** | 不需要 Homebrew、不需要编译；解压后运行 `install.sh` 即完成安装 |
| **完整 CLI** | `mo clean` / `status` / `analyze` / `optimize` / `purge` / `slim` / `uninstall` / `installer` / `history` / `touchid` / `completion` |
| **本地 Web 面板** | 单文件 Python（标准库），仅监听 `127.0.0.1`，随机 token 鉴权 |
| **Mac 应用自动安装** | 首次打开面板地址即自动把 `MoleClis.app` 装进「应用程序」（图标由 `logo.svg` 生成 icns），之后像普通 App 一样点开即可 |
| **端口可视化设置** | 面板「其他工具 → 面板端口」可随时修改端口并热切换；启动时端口被占用会弹窗让你选择新端口 |
| **磁盘分析** | 可视化大文件/目录占用，支持跳转文件位置 |
| **风扇控制** | 状态读取、转速预设、守护进程管理，写操作经 Terminal 二次确认 |
| **安全边界** | 危险动作不代执行，一律打开 Terminal 预填命令由用户回车确认 |
| **可移植** | 主程序改造为自定位模式，`<pkg>/mole` 与 `<pkg>/bin/mole` 两种布局均可运行 |

## 快速开始

```bash
git clone https://github.com/EvanTop/MoleClis.git
cd MoleClis
chmod +x install.sh && ./install.sh
# 按提示把 ~/.local/bin 加入 PATH，然后
source ~/.zshrc
mo --version      # 应输出 Mole version 1.62.0
```

启动 Web 面板：

```bash
./start-panel.sh
# 浏览器打开 http://127.0.0.1:8791
#   首次打开该地址会自动在「应用程序」里装好 MoleClis.app（Dock / 启动台可直接点开）
# 端口被占用时会弹窗让你选一个新端口
# 换端口：面板「其他工具 → 面板端口」，或临时 MOLE_PANEL_PORT=8792 ./start-panel.sh
```

安装后的落位：

| 内容 | 路径 |
|---|---|
| 主程序与子命令 | `~/.config/mole/bin/` |
| 工具库 | `~/.config/mole/lib/` |
| `mo` 别名 | `~/.local/bin/mo` |
| Mac 应用（面板自动生成） | `~/Applications/MoleClis.app` |
| 面板设置（端口等） | `~/Library/Application Support/MolePanel/settings.json` |
| 面板运行状态与日志 | `~/Library/Application Support/MolePanel/session.json`、`panel.log` |

## 目录结构

```
├── install.sh              # 一键安装（整目录安装 bin/ 与 lib/，可重复执行就地升级）
├── start-panel.sh          # 启动 Web 面板（后台脱离终端 + 端口占用处理 + 启动探活）
├── logo.svg                # 项目 logo（面板顶部与 App 图标共用）
├── LICENSE                 # GPL-3.0（继承自 Mole）
└── Mole-Package/
    ├── bin/
    │   ├── mole            # 主程序（自定位 lib/）
    │   ├── *.sh            # 全部子命令
    │   ├── analyze-go      # 磁盘分析二进制（arm64）
    │   └── status-go       # 系统状态二进制（arm64）
    ├── lib/                # core / clean / manage / optimize / ui / check / uninstall
    └── panel/
        ├── mole_panel.py   # Web 面板单文件本体
        ├── logo.svg        # 面板 logo（App 图标由它生成）
        └── mo              # 面板侧 mo 别名（运行时定位）
```

## 环境要求

- macOS（**arm64 / Apple Silicon**；`analyze-go`、`status-go` 为 arm64 二进制，Intel Mac 上仅 `mo analyze`、`mo status` 的加速路径失效，其余功能不受影响）
- Python 3.9+（macOS 自带，用于面板）
- 风扇控制依赖 AppleSMC，写转速需要 sudo

## 已知约束

- 面板固定监听回环地址，不对外暴露；token 每次启动重新生成，由服务端注入首页。
- 面板自动生成的 `MoleClis.app` 优先写入 `~/Applications`；该目录不可写时回退到 `/Applications`（可能需要管理员授权）。App 内记录的是生成时的 `mole_panel.py` 路径，移动安装目录后重新打开面板会自动重装。
- 改端口只改本机设置，不动任何系统服务；端口范围限制在 1024–65535。
- `mo update` 会从 GitHub 拉取官方新版本并覆盖本地 CLI，改造过的自定位逻辑会被官方脚本替换。
- 本仓库包含约 8MB 的 Go 二进制；后续版本更新建议以 Release 附件形式分发，避免 git 历史膨胀。

## 上游同步

Mole 与 fan-cli 均在 EvanTop 下保留了跟随上游的 fork，并由 GitHub Actions 每日自动同步，用于在上游继续迭代（新增子命令、修复缺陷、补齐参数）时能及时拿到变更：

| 上游 | Fork | 同步 workflow | 执行时间（北京时间） |
| --- | --- | --- | --- |
| [tw93/Mole](https://github.com/tw93/Mole) | [EvanTop/Mole](https://github.com/EvanTop/Mole) | `sync-upstream.yml` | 每日 02:00 |
| [iyowei/clis](https://github.com/iyowei/clis) | [EvanTop/clis](https://github.com/EvanTop/clis) | `sync-upstream.yml` | 每日 02:10 |

同步方式为 `git merge upstream/main`：无本地改动时快进，有改动时生成合并提交；一旦与上游冲突，任务会中止并给出告警，不会覆盖任何代码。也可在 Actions 页面手动 Run workflow 立即拉取。

同时，fork 完整保留了上游历史，即使原仓库被删除或归档，源码与提交记录仍可从 fork 取回，GPL-3.0 的源码提供义务因此持续可满足。

## 致谢

- [tw93/Mole](https://github.com/tw93/Mole) — Mole CLI 本体（GPL-3.0）
- [iyowei/clis](https://github.com/iyowei/clis) — `@iyowei/fan-cli`，面板风扇控制模块的命令来源

## License

本仓库中的 Mole 相关代码与二进制继承 **GPL-3.0**，详见 [LICENSE](LICENSE)。Web 面板部分由本项目自行编写，同样以 GPL-3.0 发布以保持整体兼容。

---

> 仅供个人在自己拥有的设备上使用。清理与卸载操作涉及文件删除，请务必先用 `mo clean --dry-run` 预览范围。

---

<img width="1376" height="937" alt="image" src="https://github.com/user-attachments/assets/29cf76cf-9ead-410a-bbcb-ab09b9de824f" />

- 可以设置端口；也可以直接安装应用图标，这样就不用打开浏览器再输入地址了。
