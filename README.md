# astrbot_plugin_minimax_provider

**MiniMax 统一账号接入插件** —— 用一个 MiniMax 账号登录态，驱动 AstrBot 的对话、生图/改图、视频/改视频、联网搜索、额度查询与签到积分。生图、改图、视频、改视频、联网搜索、额度查询**全部以 LLM 工具提供**，群友直接对话即可触发，无需记忆指令；另提供**全员可用的四条媒体指令**（生图/改图/视频/改视频），不经过 LLM 也能直接出片。插件图标使用 MiniMax 官方品牌资产（见文末致谢）。

适配 **AstrBot ≥ 4.30.0**。模型目录**在线自动发现**，官方上新模型无需升级插件即可使用；全部网络请求**可选走代理**；凭据**加密落盘**。

> 本插件改编自 [piexian/astrbot_plugin_mmx_cli_tool](https://github.com/piexian/astrbot_plugin_mmx_cli_tool)（MiniMax CLI 工具协议层），交互与生命周期模式参考 [astrbot_plugin_codex_provider](https://github.com/sdfsfsk/astrbot_plugin_codex_provider)。许可证 **AGPL-3.0**，见 [LICENSE](LICENSE)。

---

## ✨ 功能一览

| 能力 | 说明 |
|------|------|
| 🔐 OAuth 设备码登录 | RFC 8628 设备码 + PKCE，浏览器授权即可登录 MiniMax 账号（国内站 / 国际站），令牌自动刷新 |
| 💬 对话供应商 | 注册 `minimax_account` 供应商类型（Anthropic Messages 兼容通道），登录后自动写入「模型供应商」页，聊天模型目录实时取自官方接口 |
| 🎨 生图 / 改图 | H3 Image 系列（文生图 / 参考图编辑 / 主体参考 / 多参考图）与 image-01 系列，LLM 工具调用，自动保存并发送到聊天 |
| 🎬 视频 / 改视频 | H3 系列（文生视频 / 首帧 / 首尾帧 / 参考媒体编辑）、Hailuo 系列、S2V-01 主体参考；LLM 工具调用，后台轮询，完成后自动下载发送 |
| 🔍 联网搜索 | MiniMax Coding Plan 搜索接口，LLM 工具入口，模型在对话中自主调用；默认启动时禁用 AstrBot 自带搜索，强制只走 MiniMax（`force_minimax_search` 可关，卸载自动恢复） |
| 💰 额度查询 | 账号积分池 / 订阅套餐余量 / 开放平台 Key 余额，多 Key 池按剩余额度自动轮换 |
| 📅 签到积分 | 手动签到 + 可选每日自动签到（按天幂等，不会重复叠加） |
| 🧠 推理档位 | `default / low / medium / high / xhigh / max` 六档思考深度，指令实时切换 |
| 🛰️ 在线模型发现 | 聊天模型目录（官方实时接口，5 分钟 TTL）+ 图片/视频模型目录（官方文档页，6 小时 TTL），失败自动回退，不受插件版本限制 |
| 🌐 可选代理 | 一个 `proxy` 配置贯穿登录、对话、生图/视频、搜索、额度、模型目录与文件下载；留空直连 |
| 🛡️ 凭据安全 | Windows DPAPI / POSIX 0600 加密存储 + 文件锁 + 原子写入 + 登录纪元绑定 + 日志脱敏 |

---

## 📦 安装

### 方式一：手动安装（推荐）

1. 下载本仓库（Code → Download ZIP，或 `git clone`）。
2. 将文件夹重命名为 `astrbot_plugin_minimax_provider`，放入 AstrBot 的插件目录：
   ```
   AstrBot/data/plugins/astrbot_plugin_minimax_provider/
   ```
3. 安装依赖（在 AstrBot 使用的 Python 环境中）：
   ```bash
   pip install -r requirements.txt
   ```
   依赖清单：`httpx>=0.27`、`anthropic>=0.40`、`filelock>=3.12`、`pywin32>=306`（仅 Windows，用于 DPAPI 加密）。
4. 在 AstrBot WebUI（默认 `http://localhost:6185`）→ 插件页 → 重载插件，或重启 AstrBot。

### 方式二：WebUI 安装

在 AstrBot 插件市场 / 安装页填入仓库地址：

```
https://github.com/sdfsfsk/astrbot_plugin_minimax_provider
```

---

## 🔑 登录流程

插件支持两种凭据来源，可单独或混合使用：

### A. 账号登录（推荐，功能最全）

管理员在聊天中发送：

```
/minimax_login
```

1. 插件先询问服务区域：回复 `cn`（国内站）或 `global`（国际站），60 秒内有效。
2. 插件返回**授权链接 + 设备码**，在浏览器打开链接、登录 MiniMax 账号并确认授权。
3. 授权完成后插件自动拿到令牌，并**自动获取开放平台 API Key**、按登录区域切换接口地址。
4. 若开启 `auto_create_provider_source`（默认开启），自动在「模型供应商」页写入 `minimax_account` 源与默认模型条目（只补缺，不覆盖用户修改）。
5. 登录态过期自动刷新；刷新彻底失败时提示重新 `/minimax_login`。

登出：`/minimax_logout`（吊销令牌、清理本地凭据、注销托管供应商实例）。

### B. 手动填写 API Key

在插件配置 `api_key` 中填入一个或多个开放平台 Key（`sk-...`）。多 Key 自动组成**额度池**：按剩余额度择优轮换，额度耗尽或鉴权失败的 Key 自动停用。手动 Key 与登录获取的 Key 合并去重。

> 仅填 Key 不登录也可用生图（开放平台通道）、视频、搜索、额度查询；签到与账号积分需要账号登录态。

---

## ⌨️ 指令表

账号与设置管理指令为**管理员专用**；生图、改图、视频、改视频另有**全员可用**的媒体指令（见下表后小节），也可直接对话交给 **LLM 工具**（见下节）；联网搜索仅由 LLM 工具承担。指令前缀跟随 AstrBot 配置（默认 `/`）。

| 指令 | 权限 | 说明 |
|------|------|------|
| `/minimax_login` | 管理员 | 设备码登录（先选区域 cn/global，再浏览器授权） |
| `/minimax_logout` | 管理员 | 登出并吊销令牌、清理托管供应商 |
| `/minimax_signin` | 管理员 | 领取当日签到积分（按天幂等） |
| `/minimax_usage` | 管理员 | 账号总览：积分池、套餐余量、额度窗口、签到状态 |
| `/minimax_quota [页码\|序号]` | 管理员 | 开放平台 Key 余额明细（分页，每页 3 个；回复序号看单 Key 详情） |
| `/minimax_effort [档位]` | 管理员 | 查看/切换推理档位：`default low medium high xhigh max`，下一请求生效 |
| `/minimax_models` | 管理员 | 在线模型目录总览（聊天 + 图片 + 视频，含来源与缓存状态） |
| `/minimax_image_model [auto\|list\|refresh\|模型ID]` | 管理员 | 查看/切换/刷新图片模型；空参显示目录与当前设置 |
| `/minimax_video_model [auto\|list\|refresh\|模型ID]` | 管理员 | 查看/切换/刷新视频模型；空参显示目录与当前设置 |

**媒体输入支持**：LLM 工具的图片参数接受聊天图片 URL、插件数据目录与（可选，`allow_astrbot_temp_dir`）AstrBot 临时目录中的本地文件；视频/音频参考接受 URL 或 `mm_file://` 文件 ID。

**视频模型自动选择**：首帧+尾帧 → `video_sef_model`（留空跟随视频目录最新 H3）；主体参考 → `video_subject_model`（留空 S2V-01）；其他 → `video_model`（默认 auto 在线最新）。

### 🎨 全员媒体指令

四条媒体指令**全员可用**（无需管理员），是 LLM 工具的薄包装：模型默认值、进度提示与成果直发与工具完全一致；视频类默认转入后台生成，完成后自动把成品发到本会话。

| 指令 | 说明 |
|------|------|
| `/minimax_image <描述>` | 生图；附带/引用图片或正文给图片 URL 时**自动转改图** |
| `/minimax_edit_image <修改要求>` | 改图（H3 图片模型）；参考图来自附带/引用图片、正文 URL 或 `--ref` |
| `/minimax_video <描述>` | 视频生成；附 1–2 张图自动作首/尾帧，默认后台生成 |
| `/minimax_edit_video <修改要求>` | 改视频（H3 视频模型）；参考媒体给视频 URL / `--reference-video` 或附带图片 |

常用参数（`--flag 值` 或 `--flag=值`，带空格的值用双引号）：

- 通用：`--model 模型ID`（缺省走配置/auto 在线最新）
- 图片：`--area 1K|2K|4K`、`--ratio 16:9`、`--size 宽x高`、`--n 数量`、`--seed 整数`、`--ref 图URL,...`（可重复）、`--subject-ref 主体图`、`--watermark` / `--no-watermark`、`--no-optimize`
- 视频：`--first-frame 图`、`--last-frame 图`、`--subject-image 图`、`--duration 秒`、`--resolution 480P|768P|2K`、`--ratio 16:9`、`--reference-video 视频URL,...`、`--reference-audio 音频URL,...`、`--no-wait`（只返回任务 ID 不等成品）

示例：

```
/minimax_image 一只在樱花树下打盹的猫 --ratio 16:9 --area 2K
/minimax_edit_image 改成水彩风格 --ref https://example.com/a.png
/minimax_video 让这张图动起来 --duration 6 --resolution 768P   ← 附带图片自动作首帧
/minimax_edit_video 改成吉卜力画风 --reference-video https://example.com/v.mp4
```

> 聊天中的本地视频无法被上游拉取，改视频请给 http(s) 视频链接或 `mm_file://` 文件 ID；附带/引用的**图片**可直接使用。参数错误会回复中文提示与用法。

---

## 🤖 LLM 工具

插件按 AstrBot 官方推荐方式（`@filter.llm_tool` 装饰器注册）提供 **9 个 LLM 工具**，在 WebUI 插件详情页「LLM 工具」栏目可见，LLM 可在对话中自主调用（工具调用同样受代理与凭据管理约束）：

| 工具名 | 功能 |
|--------|------|
| `minimax_generate_image` | 文生图/参考图生成，自动保存发送；未指定尺寸时套用 `image_area`/`image_aspect_ratio` 配置 |
| `minimax_edit_image` | **改图**：H3 图片模型编辑 1–16 张参考图（`prompt` + `referenceImages` 必填），强制开启提示词优化 |
| `minimax_generate_video` | 文生视频/图生视频（首帧/首尾帧/主体参考）；默认后台等待完成后发送，`noWait=true` 只返回 task_id |
| `minimax_edit_video` | **改视频**：H3 视频模型按提示词改造参考视频/图片（`referenceVideos` ≤3 或 `referenceImages` ≤9 至少其一，可配 `referenceAudios` ≤3） |
| `minimax_video_task_get` | 查询视频任务状态 |
| `minimax_video_task_wait` | 等待视频任务完成（可续等超时任务） |
| `minimax_video_download` | 下载已完成的视频并发送 |
| `minimax_web_search` | MiniMax 联网搜索 |
| `minimax_check_quota` | 查询 Key 池额度与账号余额 |

改图需要 H3 图片模型（`MiniMax-H3-Image` / `MiniMax-H3-Image-Highspeed`），改视频需要 H3 视频模型（如 `MiniMax-H3`）；默认模型不满足时工具会返回中文提示，管理员用 `/minimax_image_model`、`/minimax_video_model` 切换即可。

对话示例（全员可用，无需指令）：

```
画一只在樱花树下打盹的猫
把这张图改成水彩风格          ← 附图片，LLM 自动调用 minimax_edit_image
让这张图动起来                ← 附图片，LLM 自动调用 minimax_generate_video
把这段视频改成吉卜力画风      ← 附视频链接，LLM 自动调用 minimax_edit_video
搜一下 MiniMax 最近的新闻     ← LLM 自动调用 minimax_web_search
```

生图/改图/视频/改视频/等待下载属于**后台媒体任务**：插件通过 AstrBot 后台任务机制跟踪，会话停止信号可中断等待；插件重载/停用时所有在途任务安全取消，不会泄漏连接。

**进度提示与成果直发**：生图/改图/视频/改视频四个工具在开始生成时会先发送进度提示（🎨 图片约 30 秒–2 分钟 / 🎬 视频约几分钟），完成后直接把本地图片/视频发送到聊天，并告知 LLM 无需重复描述成果或声称无法发送；本地下载失败时回退返回远程链接，由 LLM 自行处理。

**搜索入口强制接管**：`force_minimax_search` 默认开启——插件启动时自动关闭 AstrBot 自带联网搜索（`provider_settings.web_search`），`minimax_web_search` 成为唯一搜索工具；若自带搜索原本开启，插件会写标记文件记录，卸载/停用或关闭该开关时自动恢复原值，不会永久改动用户设置。

---

## ⚙️ 配置项

在 WebUI 插件配置页修改（`_conf_schema.json`）：

| 配置 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `api_key` | list | `[]` | 开放平台 Key，可多个；与登录 Key 合并去重、按额度轮换 |
| `region` | string | `cn` | 兜底区域（`cn`/`global`）；登录后自动跟随账号区域 |
| `proxy` | string | 空 | HTTP 代理，如 `http://127.0.0.1:10808`；**留空直连**；修改后重载插件生效 |
| `base_url` | string | 空 | 开放平台地址覆盖，一般无需填写 |
| `timeout` | int | `300` | 开放平台请求超时（秒） |
| `thinking_effort` | string | `default` | 推理档位：`default/low/medium/high/xhigh/max` |
| `auto_signin` | bool | `false` | 每 30 分钟巡检自动签到（按天幂等） |
| `auto_create_provider_source` | bool | `true` | 登录时自动写入 minimax_account 供应商源与模型条目 |
| `allow_astrbot_temp_dir` | bool | `true` | 允许读取 AstrBot 临时目录中的聊天图片 |
| `video_poll_interval` | int | `5` | 视频后台轮询间隔（秒） |
| `video_timeout` | int | `600` | 视频等待超时（秒）；超时任务仍在云端继续 |
| `image_model` | string | `auto` | 图片模型：`auto` 在线最新，或固定模型 ID |
| `video_model` | string | `auto` | 视频模型：`auto` 在线最新（按区域过滤），或固定 ID |
| `video_sef_model` | string | 空 | 首尾帧默认模型；留空跟随 video_model 解析结果 |
| `video_subject_model` | string | 空 | 主体参考默认模型；留空 S2V-01 |
| `image_area` | string | `2K` | LLM 生图/改图工具未指定尺寸时的默认面积档位（`1K/2K/4K`，仅 H3） |
| `image_aspect_ratio` | string | 空 | LLM 生图/改图工具未指定比例时的默认宽高比；留空由模型决定 |
| `force_minimax_search` | bool | `true` | 启动时关闭 AstrBot 自带联网搜索（`provider_settings.web_search`），强制只走 `minimax_web_search`；插件卸载/停用或关闭开关时自动恢复原值 |

---

## 🛰️ 在线模型自动发现（不硬编码、不受版本限制）

插件的模型名单**不写死在代码里**，三级来源自动回退：

1. **聊天模型目录**：实时请求官方公开接口
   `{agent域名}/mavis/api/v1/models?region=cn|en&buildEnv=prod`，
   TTL 跟随服务端下发（默认 **5 分钟**）。官方上新聊天模型后，`/minimax_models` 与供应商「获取模型列表」很快可见，无需升级插件。
2. **图片 / 视频模型目录**：实时解析官方文档页
   <https://platform.minimax.cn/docs/guides/models-intro>，
   成功缓存 **6 小时**；抓取失败 **5 分钟**后重试，期间沿用上次成功目录（`stale`）。
3. **三级回退**：`official`（在线最新）→ `stale`（上次成功缓存）→ `builtin`（内置兜底名单，仅保证离线可用）。
   `/minimax_image_model`、`/minimax_video_model`、`/minimax_models` 会标注当前目录来源与告警。

`auto` 策略：图片自动选官方最新旗舰 H3 Image；视频按登录区域过滤 H3 能力后选最新可用模型。手动固定模型 ID 后不再自动替换，随时可切回 `auto`。

---

## 🌐 代理说明

`proxy` 一处配置，全链路生效：

- OAuth 设备码登录 / 令牌刷新 / 吊销
- 对话供应商（Anthropic 兼容通道，含流式）
- 生图 / 视频提交、任务查询、**成品文件下载**
- 联网搜索、额度查询、签到
- 聊天模型目录 + 媒体模型文档页抓取

留空即直连。示例：`http://127.0.0.1:10808`、`http://127.0.0.1:7890`。修改后需**重载插件**。日志不回显代理地址与凭据明文。

---

## 🛡️ 凭据安全

- **加密落盘**：Windows 使用 DPAPI（当前用户 scope），POSIX 使用 0600 权限文件；令牌与开放平台 Key 分别存于插件数据目录 `auth.json` / `open_api_key.json`（已加入 `.gitignore`，不会入库）。
- **并发安全**：文件锁（filelock）+ 临时文件原子替换，多实例/热重载不损坏凭据。
- **登录纪元绑定**：每次登录生成新 epoch，旧纪元异步回调不会覆盖新登录态；登出即失效。
- **单飞刷新**：令牌刷新 single-flight + CAS 写回，避免并发刷新竞态；仅致命错误（invalid_grant 等）才清除登录态。
- **日志脱敏**：Key 仅显示掩码（前 4 后 4），不回显响应体、令牌与代理地址。

---

## 🧩 供应商接入细节

- 供应商类型 / 源 ID：`minimax_account`（Anthropic Messages 兼容，路径前缀 `/mavis/api/v1/llm`）。
- 登录后自动创建源（可关），API Key 占位符由插件运行时注入真实令牌；用户在 WebUI 修改的条目不会被覆盖（只补缺）。
- 推理档位经 `effort_getter` 实时读取，`/minimax_effort` 切换后下一请求生效。
- 热重载安全：`initialize/terminate` 闭环，重载时注销适配器、清理模块级令牌来源、回收托管供应商实例并保留热标记，不残留幽灵实例。

---

## 🩺 常见问题

| 现象 | 排查 |
|------|------|
| 登录链接打不开 / 授权超时 | 检查网络或配置 `proxy`；设备码 10 分钟内有效，过期重新 `/minimax_login` |
| 提示重新登录 | 刷新令牌失效（改密/吊销），重新 `/minimax_login` 即可 |
| 生图报 resolution 不支持 | image-01 系列不支持面积档位，让 LLM 不传 area/resolution，或用 `/minimax_image_model` 切到 H3 模型 |
| 视频等待超时 | 任务仍在云端继续，用 LLM 工具 `minimax_video_task_wait` / `minimax_video_download` 续等取件，或调大 `video_timeout` |
| 供应商页没有模型 | 确认已登录或已填 Key；点「获取模型列表」触发在线目录刷新 |
| 目录显示 stale/builtin | 官方接口/文档页暂时不可达（可配代理），恢复后自动回到 official |
| 额度查询某 Key 停用 | 该 Key 额度耗尽或鉴权失败被自动隔离，补充新 Key 或重新登录 |

---

## 🧪 开发

```bash
# 在 AstrBot 根目录（PYTHONPATH 指向 AstrBot 源码）
python -m pytest astrbot_plugin_minimax_provider/tests -q
python -m compileall astrbot_plugin_minimax_provider
```

测试覆盖：OAuth 协议、模型目录解析与 TTL 回退、媒体模型发现、改图/改视频工具与默认面积/比例注入、九工具注册一致性、进度提示与成果直发、全员媒体指令参数解析/媒体提取/编排决策、搜索策略禁用与恢复等（174 项）。

## 📄 许可证与致谢

- 本插件：**AGPL-3.0**（见 [LICENSE](LICENSE)）。
- 协议层改编自 [piexian/astrbot_plugin_mmx_cli_tool](https://github.com/piexian/astrbot_plugin_mmx_cli_tool)，感谢原作者。
- 交互/生命周期模式参考 [astrbot_plugin_codex_provider](https://github.com/sdfsfsk/astrbot_plugin_codex_provider)。
- 模型与接口文档：[MiniMax 开放平台](https://platform.minimax.cn/docs/guides/models-intro)。
- 插件图标 `logo.png`：取自 [MiniMax 官方品牌资产](https://www.minimax.io/brand-vi)（竖版品牌色透明底，等比缩放至 256×256，符合 AstrBot 插件 Logo 1:1 规范）；MiniMax 名称与标识商标归 MiniMax 所有，仅作来源标识，未做变形或再设计。

> 免责声明：本插件为社区作品，与 MiniMax 官方无隶属关系。请遵守 MiniMax 服务条款与当地法律法规，生成内容的合规性由使用者负责。
