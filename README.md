<img align="right" src="logo.png" width="108" height="108" alt="Seio娘戴着耳机听音乐" />

# Astrbot Seio娘的音乐库

[![Release](https://img.shields.io/badge/release-v1.5.3-e65b71)](https://github.com/TZYCeng/astrbot_plugin_tzyc_music/releases/tag/v1.5.3)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.9%2B-6566c9)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab)](https://www.python.org/)
[![MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-red.svg)](LICENSE)

**想把一首歌分享给群友？把歌名发给 Seio娘，再回一个数字。** 可以听语音、收文件，也可以只发一张音乐分享卡。当前曲库来自网易云音乐，日常点歌不用接入大模型。

[安装与配置](docs/CONFIGURATION.md) · [Docker 路径映射](docs/CONFIGURATION.md#docker-与跨系统发送) · [下载与更新](https://github.com/TZYCeng/astrbot_plugin_tzyc_music/releases) · [反馈问题](https://github.com/TZYCeng/astrbot_plugin_tzyc_music/issues)

## 安装

在 AstrBot WebUI 的插件管理页，用下面的仓库地址安装。保存配置后重载插件。

```text
https://github.com/TZYCeng/astrbot_plugin_tzyc_music
```

**从旧版升级？** 直接更新即可。v1.5.3 换了名字和图标，保留原插件标识 `astrbot_plugin_ncm_player`、数据目录和管理指令。无需卸载、清空配置或同时安装两个版本。

## 在聊天里点歌

1. 发 `我想听晚风` 或 `/点歌 晚风`。选歌图会列出歌名、歌手、专辑和时长。
2. 回 `2` 分享第二首，或回复 `取消`。自然语言的选单保留 5 分钟，指令选单保留 2 分钟。各选各的，不用等其他人选完。
3. 已经知道想听哪个版本？发 `/直接点歌 歌名 歌手`，直接选搜索结果的第一首。英文歌名中的空格也会保留。

<p align="center"><img src="docs/selection.png" width="490" alt="晚风的选歌示例：五首歌的光盘封面、序号和时长" /></p>

| 播放封面图 | 热评卡片 |
| :---: | :---: |
| ![播放封面图示例](docs/playing.png) | ![热评卡片示例](docs/comment.png) |

以上是用插件实际渲染的示例，歌名、封面和评论为演示素材。播放封面图、热评和歌词可以分别关闭。喜欢简洁的聊天窗口，也可以只保留音乐分享卡。

## 选一种发送方式

| 我想要…… | 在配置里这样选 | 注意事项 |
| --- | --- | --- |
| 先试语音，不行再换方式 | `send_mode=auto` | 默认按语音、文件、原生音乐卡、链接依次尝试。 |
| 只分享一个歌曲入口 | `send_mode=card` | 不下载或探测音频。若不需要热评和歌词，请同时关闭这两项。 |
| 收到音频文件 | `send_mode=file`、`load_mode=file` | 协议端必须能读取同一份文件。 |
| 两边没有共享目录 | `send_mode=voice`、`load_mode=base64` | 音频随消息传输，建议先试较低音质，注意消息大小限制。 |
| 让协议端自行下载 | `send_mode=voice`、`load_mode=url` | 需要协议端能独立访问直链；不能同时上传本地文件。 |

**原生音乐卡和播放封面图不一样。** 前者由协议端根据歌曲 ID 生成，后者是带封面、歌手与音质的图片，只在语音或文件发送成功后展示。原生卡和文件上传主要面向 aiocqhttp / OneBot，其他平台取决于适配器能力。只改路径映射不能代替挂载共享目录。

<details>
<summary>查看账号、音质和管理员指令</summary>

内置 API 默认关闭。要登录，可以开启 `ncm_api_embedded` 后重载，或配置可信的自部署 API。内置服务首次使用会下载并校验对应系统的程序。登录凭据属于当前插件实例，不是每位群友各自的账号。

| 指令 | 用途 |
| --- | --- |
| `/网易云登录` | 管理员私聊扫码登录。 |
| `/网易云验证码登录` | 管理员私聊发送此命令，不带手机号或验证码，再按提示操作。 |
| `/网易云诊断` | 管理员私聊查看账号复核、服务状态和最近一次点歌的回退原因。 |
| `/网易云退出登录` | 清除本地扫码或短信登录；手动网页 Cookie 需在配置页关闭或删除。 |
| `/网易云清理缓存` | 清理临时文件和选单，保留正在使用的音频和当前二维码。 |
| `/网易云删除API`、`/网易云重装API` | 管理插件托管的内置服务，同时保存内置开关。 |

音频按配置尝试 API 账号、独立网页账号或网页接口、Meting 和官方外链。可选标准、较高、极高、无损、Hi-Res、母带六档；实际可用内容与音质取决于来源、账号授权及协议端支持。请只使用有权访问和分享的内容。

**只使用可信 API，认证地址请填写最终地址。** 不要把 Cookie、登录二维码、手机号、验证码或未脱敏的日志发到群聊或 Issue。详见 [配置、部署和数据目录](docs/CONFIGURATION.md)。

</details>

## 开发与版本

v1.5.3 重点修复选歌互相干扰、旧登录写回、音频分段误判和纯卡片仍依赖下载等问题。多曲库和主题自定义仍在规划中，详见 [更新日志](CHANGELOG.md)。

```bash
python -m pip install -r requirements.txt ruff
python -m ruff check .
python -m ruff format --check .
python -m unittest discover -s tests -t . -v
```

常规测试用本机 HTTP 服务和宿主替身，不要求真实账号。只有显式设置 `NCM_RELEASE_SMOKE=1` 时才会下载并执行上游服务做生命周期冒烟测试。

## 许可与第三方声明

自 v1.5.3 起，本项目采用 [MITNC-1.0（MIT + NO CLAUDE）](LICENSE)，属于源码可用许可，不是标准 MIT。既有版本按各自随附的许可使用，第三方组件保留原许可。可选内置服务使用 [api-enhanced v4.40.1](https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced/releases/tag/v4.40.1)，不在本仓库分发二进制。见 [上游许可与致谢](docs/THIRD_PARTY.md)。代码许可不代表音乐、歌词或封面的再分发授权。

## Core Engineer

| GPT-6.3 Astra | Kimi K3 |
| :---: | :---: |
| [<img src="code_engineer/avatars/gpt-6.3astra.png" width="200" height="200" alt="GPT-6.3 Astra 头像" />](code_engineer/gpt-6.3astra.webp) | [<img src="code_engineer/avatars/kimi-k3.png" width="200" height="200" alt="Kimi K3 头像" />](code_engineer/kimi-k3.webp) |

点击头像查看全身立绘 · [图片与署名规范](code_engineer/README.md)
