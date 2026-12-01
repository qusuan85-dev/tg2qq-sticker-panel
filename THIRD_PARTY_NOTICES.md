# 第三方组件与许可声明

本项目**源码**采用 MIT 许可（见 [LICENSE](LICENSE)）。
但发布包中捆绑了第三方二进制，其许可与本项目不同，分发时必须一并遵守。

---

## 1. FFmpeg（GPL v3 —— 对**再分发**有强约束）

| 项 | 内容 |
| :--- | :--- |
| 组件 | `ffmpeg.exe` |
| 版本 | `ffmpeg 9.1-essentials_build-www.gyan.dev` |
| 提供方 | [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) |
| 许可 | **GNU General Public License v3.0 or later** |
| 为何是 GPL | 该构建启用了 `--enable-gpl --enable-version3`，包含 libx264 / libx265 等 GPL 组件 |

FFmpeg 源码：<https://git.ffmpeg.org/ffmpeg.git>（构建脚本见 gyan.dev 站点）

**再分发义务**：如果你把本项目的绿色包（内含 `ffmpeg.exe`）分发给他人，需要
（1）随附 GPL 许可证全文；（2）提供获取对应源码的方式（写明下载地址，或提供副本）。
**如果你不想承担这些义务**：从发布包中删除 `resources/bin/ffmpeg.exe`。
此时静态 `.webp` 贴纸仍可导入，但 `.webm` / `.tgs` 视频与矢量贴纸的转码功能不可用。

本项目**不修改** FFmpeg，仅以独立进程方式调用（`subprocess`），不存在链接关系。

---

## 2. 主要 Python 依赖

| 依赖 | 许可 | 用途 |
| :--- | :--- | :--- |
| PySide6（Qt for Python） | LGPL v3 / 商业双许可 | GUI 框架 |
| Pillow | HPND（Pillow License） | 静态图处理、缩略图 |
| httpx | BSD-3-Clause | Bot API 下载 |
| rlottie-python | LGPL v2.1 | `.tgs` 矢量贴纸解码（内含 `rlottie.dll`） |
| Telethon | MIT | 账号同步（MTProto 用户登录） |
| python-socks | Apache-2.0 | Telethon 走代理所需 |

> PySide6 与 rlottie 均为 **LGPL**：以独立进程/动态链接方式使用时，本项目源码可以
> 保持 MIT；但再分发时需保留其许可声明，并允许用户替换这些库。
> 本项目未修改 PySide6 与 rlottie 的任何源码。

---

## 3. 内容版权

本项目**不包含**任何 Telegram 贴纸内容。用户导入的贴纸版权归原作者/
Telegram 用户所有，请勿二次分发受版权保护的贴纸包。
仓库中的 `data/` 目录（含已导入贴纸）已被 `.gitignore` 排除，从未进入版本库。

---

## 4. 商标

Telegram、Qt、QQ、微信等名称与商标归各自所有者所有。
本项目与 Telegram、腾讯官方**无任何隶属或背书关系**。
