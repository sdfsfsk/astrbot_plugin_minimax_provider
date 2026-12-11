# astrbot_plugin_minimax_provider

**MiniMax 统一账号接入插件** —— 用一个 MiniMax 账号登录态，驱动 AstrBot 的对话、生图、视频生成、联网搜索、额度查询与签到积分。

适配 **AstrBot ≥ 4.30.0**。模型目录**在线自动发现**，官方上新模型无需升级插件即可使用；全部网络请求**可选走代理**；凭据**加密落盘**。

> 本插件改编自 [piexian/astrbot_plugin_mmx_cli_tool](https://github.com/piexian/astrbot_plugin_mmx_cli_tool)（MiniMax CLI 工具协议层），交互与生命周期模式参考 [astrbot_plugin_codex_provider](https://github.com/sdfsfsk/astrbot_plugin_codex_provider)。许可证 **AGPL-3.0**，见 [LICENSE](LICENSE)。

---

## ✨ 功能一览

| 能力 | 说明 |
|------|------|
| 🔐 OAuth 设备码登录 | RFC 8628 设备码 + PKCE，浏览器授权即可登录 MiniMax 账号（国内站 / 国际站），令牌自动刷新 |
| 💬 对话供应商 | 注册 `minimax_account` 供应商类型（Anthropic Messages 兼容通道），登录后自动写入「模型供应商」页，聊天模型目录实时取自官方接口 |
| 🎨 生图 | H3 Image 系列（文生图 / 图生图 / 主体参考 / 多参考图）与 image-01 系列，自动保存并发送到聊天 |
| 🎬 视频生成 | H3 系列（文生视频 / 首帧 / 首尾帧 / 多模态参考）、Hailuo 系列、S2V-01 主体参考；后台轮询，完成后自动下载发送 |
| 🔍 联网搜索 | MiniMax Coding Plan 搜索接口，LLM 工具与直接指令双入口 |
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

管理指令仅**管理员**可用；生成/搜索指令全员可用。指令前缀跟随 AstrBot 配置（默认 `/`）。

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
| `/minimax_image <描述> [旗标]` | 全员 | 生成图片并发送（旗标见下） |
| `/minimax_video <描述> [旗标]` | 全员 | 生成视频，后台完成后自动发送（旗标见下） |
| `/minimax_search <关键词>` | 全员 | MiniMax 联网搜索，返回前 5 条结果 |

### 生图旗标 `/minimax_image`

```
/minimax_image 一只在樱花树下打盹的猫 --area 2K --aspect-ratio 16:9
/minimax_image 把这张图改成水彩风格 --subject-ref        ← 空值旗标：自动取本条消息里的图片
/minimax_image 参考这两张图的构图 --reference-image <图1> --reference-image <图2>
```

| 旗标 | 说明 |
|------|------|
| `--model <ID>` | 指定模型；`auto` 或省略走配置默认（在线最新） |
| `--area <1K\|2K\|4K>` | H3 面积档位；未指定时用配置 `image_area`（默认 2K） |
| `--resolution <档位>` / `--width` `--height` | 分辨率/宽高（image-01 宽高须 512–2048 且为 8 的倍数） |
| `--aspect-ratio <比例>` | 宽高比，如 16:9、9:16、1:1、21:9 |
| `--n <数量>` | 生成张数（H3 最多 10，其他最多 9） |
| `--subject-ref [图片]` | 主体参考；空值自动取消息图片（与 `--reference-image` 互斥） |
| `--reference-image <图片>` | 参考图，可重复多次（H3） |
| `--size <auto\|宽x高>` / `--seed` | H3 尺寸 / image-01 随机种子 |
| `--response-format <url\|base64>` | 返回形式，默认 url |
| `--prompt-optimizer` / `--aigc-watermark` | 提示词优化 / AIGC 水印开关 |

图片引用支持：消息内图片、聊天图片 URL、插件数据目录与（可选）AstrBot 临时目录中的文件。

### 视频旗标 `/minimax_video`

```
/minimax_video 海浪拍打礁石，电影感 --duration 6 --resolution 1080P
/minimax_video 让这张图动起来 --first-frame            ← 空值旗标：自动取消息图片
/minimax_video 从图1过渡到图2 --first-frame <图1> --last-frame <图2>
/minimax_video 这只猫在跳舞 --subject-image <猫图>      ← S2V-01 主体参考
/minimax_video 一段延时摄影 --no-wait                   ← 只提交任务，稍后用 LLM 工具取结果
```

| 旗标 | 说明 |
|------|------|
| `--model <ID>` | 指定模型；省略按场景自动选择（见下） |
| `--first-frame [图片]` / `--last-frame [图片]` | 首帧 / 尾帧；空值自动取消息图片（最多 2 张） |
| `--subject-image [图片]` | 主体参考图（与首尾帧互斥），默认走 S2V-01 |
| `--duration <秒>` / `--resolution` / `--ratio` | 时长 / 分辨率 / 画面比例（H3 参数） |
| `--poll-interval <秒>` | 本次任务的轮询间隔 |
| `--callback-url <URL>` | 云端回调地址（可选） |
| `--no-wait`（`--async`） | 只提交不等待，返回 task_id，之后用 LLM 工具查询/下载 |

**模型自动选择**：首帧+尾帧 → `video_sef_model`（留空跟随视频目录最新 H3）；主体参考 → `video_subject_model`（留空 S2V-01）；其他 → `video_model`（默认 auto 在线最新）。

---

## 🤖 LLM 工具

插件向 AstrBot 注册 7 个 FunctionTool，LLM 可在对话中自主调用（工具调用同样受代理与凭据管理约束）：

| 工具名 | 功能 |
|--------|------|
| `minimax_generate_image` | 生成图片（文生图/图生图/参考图），自动保存发送 |
| `minimax_generate_video` | 提交视频生成；默认后台等待完成后发送，`noWait=true` 只返回 task_id |
| `minimax_video_task_get` | 查询视频任务状态 |
| `minimax_video_task_wait` | 等待视频任务完成（可续等超时任务） |
| `minimax_video_download` | 下载已完成的视频并发送 |
| `minimax_web_search` | MiniMax 联网搜索 |
| `minimax_check_quota` | 查询 Key 池额度与账号余额 |

视频生成属于**后台媒体任务**：插件通过 AstrBot 后台任务注册表跟踪，会话停止信号可中断等待；插件重载/停用时所有在途任务安全取消，不会泄漏连接。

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
| `image_area` | string | `2K` | 直接指令生图默认面积档位（`1K/2K/4K`，仅 H3） |
| `image_aspect_ratio` | string | 空 | 直接指令生图默认宽高比；留空由模型决定 |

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
| 生图报 resolution 不支持 | image-01 系列不支持面积档位，去掉 `--area/--resolution` 或改用 H3 模型 |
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

测试覆盖：OAuth 协议、模型目录解析与 TTL 回退、媒体模型发现、指令旗标解析等（117 项）。

## 📄 许可证与致谢

- 本插件：**AGPL-3.0**（见 [LICENSE](LICENSE)）。
- 协议层改编自 [piexian/astrbot_plugin_mmx_cli_tool](https://github.com/piexian/astrbot_plugin_mmx_cli_tool)，感谢原作者。
- 交互/生命周期模式参考 [astrbot_plugin_codex_provider](https://github.com/sdfsfsk/astrbot_plugin_codex_provider)。
- 模型与接口文档：[MiniMax 开放平台](https://platform.minimax.cn/docs/guides/models-intro)。

> 免责声明：本插件为社区作品，与 MiniMax 官方无隶属关系。请遵守 MiniMax 服务条款与当地法律法规，生成内容的合规性由使用者负责。
