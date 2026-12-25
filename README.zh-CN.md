# lgtv-auto — Linux 与 LG webOS 电视电源/输入源联动自动化方案

[English](README.md) | 简体中文

适用于使用 `systemd` 的 Linux 桌面（兼容 `NetworkManager`、`systemd-networkd`、`dhcpcd`、`iwd` 等常见网络管理器，适用于 Arch Linux / Fedora / Ubuntu 等）与支持加密 IP Control（2018+ webOS）的 LG 电视（如 C1 / C2 / C3 / C4 / G3 等）。

不依赖外部二进制，纯 Python 直接实现 LG 加密 IP Control 协议（TCP `9761` + AES-128）与 Wake-on-LAN，可精确读取电视当前输入源与信号状态（`CURRENT_APP`）。

## 功能一览

![lgtv-auto 自动化决策流程](docs/workflow-zh.png)

### 场景速览

- **开机 / 休眠唤醒**
  - 电视已开且有活跃画面（其他有信号 HDMI 或内置 App）→ **保持不动**（不打扰正在观看的画面）。
  - 电视已开但当前外接输入无信号（`Signal:No`）→ **直接切到本机输入源**（如 `hdmi3`）。
  - 电视处于关机 → **有线 WoL 唤醒**，启动就绪后自动切到本机输入源。
- **休眠 / 关机**
  - 电视正在使用其他有信号的 HDMI 或内置 App（YouTube / Netflix 等）→ **保持开机不动**。
  - 电视在本机输入源（`hdmi3`）或外接无信号 → **先切到备选源**（如 `hdmi1`）并检测其信号（最长等待 `fallback_probe_timeout`，默认 `1.0` 秒）：
    - 检测到有信号（`Signal:Yes`）→ **留在该输入源并保持开机**。
    - 无信号或未接（`Signal:No`）→ **关闭电视**。*（如不希望无信号时短暂切过去，可将 `switch_to_active_fallback_on_poweroff` 设为 `false` 直接关机。）*
- **重启（Reboot）** → **直接跳过**（不关电视，方便查看 BIOS / 引导画面）。
- **桌面热键**（`lgtv-auto toggle-input`）→ 一键在 `hdmi3` ⇄ `hdmi1` 之间往返切换（约 15 ms，免 `sudo`）。

<details>
<summary>底层实现机制（systemd / 网络栈兼容）</summary>

- **休眠前**：常驻守护进程持有 `systemd-logind` 的 `sleep` 延迟抑制器，在 `PrepareForSleep(true)` 阶段趁有线网卡仍处于活动状态完成探测与控制。
- **唤醒后**：监听 `PrepareForSleep(false)`，直接通过内核接口等待网卡 `carrier=1` 且局域网网关/电视真实可达后再检测状态，不依赖特定网络管理器。
- **关机与重启区分**：通过 `ExecStop` 排在常见网络服务（`network.target`、`NetworkManager`、`systemd-networkd`、`dhcpcd`、`iwd`）停止之前执行，并检查 `systemctl list-jobs`，仅在 `poweroff.target` / `halt.target` 时动作，自动跳过 `reboot.target`。

</details>

## 环境依赖

- Linux + `systemd`（支持 `systemd-logind`）
- Python 3.10+
- 系统级 Python 包：
  - `cryptography`（Arch: `python-cryptography`；Debian/Ubuntu: `python3-cryptography`；Fedora: `python3-cryptography`）
  - PyGObject / `gi`（Arch: `python-gobject`；Debian/Ubuntu: `python3-gi`；Fedora: `python3-gobject`）

## 第一步：在 LG 电视上开启 IP 控制

1. 强烈建议电视连接**有线网口**，并在路由器中为电视有线 MAC 绑定**静态 DHCP IP**。
2. 遥控器打开 **所有设置**，高亮 **网络 / 连接** 菜单（不要按确认进入），快速按数字键 **`82888`** 打开隐藏的「IP 控制设置」界面。
3. 打开 **网络 IP 控制** 和 **网络唤醒（Wake on LAN）**。
4. 点击 **产生代码（Generate Keycode）**，记下 8 位加密代码（注意区分数字 `0` 和字母 `O`；以后切勿再点「产生代码」，否则旧代码会立刻作废）。

## 第二步：配置与安装

所有设备相关参数（IP、MAC、Keycode、输入源、超时、开关策略）均独立在配置文件中。

### 方式 A：Arch Linux 打包安装（`makepkg` / `pacman`，推荐）

```bash
# 直接构建并安装为 pacman 软件包
makepkg -si

# 1. 填写你的电视 IP、MAC 和 8 位加密代码
sudo $EDITOR /etc/lgtv-auto.conf

# 2. 授予当前用户组读权限，方便免 sudo 触发桌面热键
sudo chgrp "$USER" /etc/lgtv-auto.conf

# 3. 启用并启动 systemd 服务
sudo systemctl enable --now lgtv-auto.service
```

卸载方式：`sudo pacman -R lgtv-auto`（如需同时清理配置备份可用 `sudo pacman -Rn lgtv-auto`）。

### 方式 B：通用 Linux 脚本安装（`install.sh`）

```bash
# 1. 复制配置模板并填写你自己的电视信息
cp lgtv-auto.conf.example lgtv-auto.conf
$EDITOR lgtv-auto.conf

# 2. 一键安装并启用 systemd 服务
sudo ./install.sh
```

> 说明：
> - `.gitignore` 已忽略 `lgtv-auto.conf`，不会把你的个人 IP / MAC / Keycode 提交到 Git 仓库。
> - `install.sh` 会自动将 `/etc/lgtv-auto.conf` 权限设为 `640`（属组默认为当前 `sudo` 用户主组），因此当前桌面用户可以直接**免 `sudo`** 执行 `lgtv-auto` 命令或绑定桌面热键。

## 第三步：配置热键切换输入源（如 HDMI3 ↔ HDMI1）

在配置文件 `/etc/lgtv-auto.conf` 的 `[tv]` 段设置需要往返切换的端口：

```ini
toggle_inputs = hdmi3, hdmi1
```

以 **KDE Plasma** 为例：
1. 打开 **系统设置 → 键盘 → 快捷键 → 添加新项 → 命令或脚本**。
2. 命令填写：
   ```bash
   lgtv-auto toggle-input
   ```
   （也可以显式传参覆盖配置，例如 `lgtv-auto toggle-input hdmi3 hdmi1` 或单独绑定 `lgtv-auto input hdmi1`。）
3. 分配顺手的快捷键（例如 `Meta+F1` 或 `Ctrl+Alt+H`）。

> 提示：桌面环境快捷键在未锁屏状态下生效；只要键盘仍连接在本机，切到另一路 HDMI 后盲按同一个热键即可切回电脑画面。

## 常用命令与排障

```bash
# 查看电视状态、当前输入源、信号状态以及安全关机判断结果
lgtv-auto status

# 演练关机判断（不实际关电视）
lgtv-auto safe-off --dry-run

# 演练输入源切换（不实际切换）
lgtv-auto toggle-input --dry-run

# 手动切到指定输入源
lgtv-auto input hdmi1
lgtv-auto input hdmi3

# 查看守护进程及历次休眠/唤醒/开关机日志
journalctl -u lgtv-auto.service -n 50 --no-pager
```

### 常见问题

- **备选输入源（如 `HDMI1`）无信号时，为什么电视会先短暂切过去再关机？**：LG 9761 端口的 `CURRENT_APP` 只能查询当前正在显示的那一路输入是否有信号，且不少关机/睡眠设备仍会保持 HDMI 热插拔电平（`Hot plug:Connected Signal:No`），因此必须切过去等待最多 `fallback_probe_timeout`（默认 `1.0` 秒）确认无画面后再关机。如果更倾向直接关机而不闪烁，可在 `/etc/lgtv-auto.conf` 中设置 `switch_to_active_fallback_on_poweroff = false`（约 15 ms 直接关电视）。
- **电视自定义 HDMI 名称 / PC 模式图标被重置**：LG webOS 电视使用传统 `INPUT_SELECT hdmiX` 指令切输入源时可能会重置用户自定义的端口名称。本项目默认（`input_switch_method = auto`）对 `hdmi1`～`hdmi4` 改用 `APP_LAUNCH com.webos.app.hdmiX` 切换以保留自定义名称与图标，仅在极少数机型不接受时自动回退至 `INPUT_SELECT`。
- **`TV closed connection without response`**：通常是 Keycode 填错（尤其是把数字 `0` 写成了字母 `O`）或电视里重新点了「产生代码」导致旧码失效。
- **为什么不用 `/usr/lib/systemd/system-sleep/`？**：使用 `NetworkManager` 时，`system-sleep` 钩子往往在网卡已休眠断网后才执行。本方案通过 `systemd-logind` 的 `sleep` 延迟抑制器在 `PrepareForSleep(true)` 瞬间发包，避免断网竞态。
- **电视偶发 9761 端口无响应**：LG webOS 后台 IP 控制服务偶发假死时，遥控器关机只是待机，拔掉电视电源等待 1 分钟再插电冷重启即可恢复。

## 卸载

```bash
sudo ./uninstall.sh          # 保留 /etc/lgtv-auto.conf
sudo ./uninstall.sh --purge  # 连同配置文件一起删除
```

## 许可证与致谢

本项目基于 **MIT + NO CLAUDE License (MITNC-1.0)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`）发布，完整条款请参阅 [LICENSE](LICENSE)。

特别感谢 **[WesSouza/lgtv-ip-control](https://github.com/WesSouza/lgtv-ip-control)**（MIT 许可证）项目对本项目的启发，以及其在 LG webOS 加密 IP Control 协议、控制指令与响应格式方面提供的重要参考。
