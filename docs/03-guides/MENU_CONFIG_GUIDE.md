# `menu_config.json` 菜单配置与命令参考手册

本文档列出 `wechat-mac-rpa/data/menu_config.json` 每一级字段、节点类型、已注册 Python 命令（`handler`）及其返回值路由规则，供配置和扩展菜单式交互时查阅。

- 引擎实现：`src/bot/menu_flow.py`
- 默认命令注册：`src/bot/menu_handlers.py`、`src/bot/enforce_account.py`
- 默认配置文件：`wechat-mac-rpa/data/menu_config.json`（参考模板 `wechat-mac-rpa/data/menu_config.json.example` 复制创建；支持按文件 `mtime_ns` 自动热加载，无需重启 Bot；JSON 语法错误时保留上次有效配置）

---

## 一、启用开关与环境变量

| 配置位置 | 键名 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `.env` | `ENABLE_MENU_FLOW` | `0` | 全局总开关，`1/true/yes/on` 开启 |
| `.env` | `MENU_CONFIG_PATH` | `data/menu_config.json` | 自定义菜单 JSON 路径（相对路径基于 `wechat-mac-rpa/`） |
| `.env` | `ENFORCE_CLI_DLL` | 无（必填） | `EnforceCli.dll` 绝对路径（账号登录等游戏服务命令使用，未配置时返回错误提示） |
| `.env` | `DOTNET_BIN` | `dotnet` | `.NET` 可执行文件名或绝对路径 |
| `data/group_config.json` | `groups.<群名>.menu_flow` | 继承 `ENABLE_MENU_FLOW` | 按群单独开启或关闭菜单功能 |

---

## 二、顶层结构

```json
{
  "settings": { ... },
  "triggers": { "<入口触发词>": "<起始节点ID>" },
  "nodes": { "<节点ID>": { "type": "...", ... } }
}
```

| 顶层字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `settings` | `object` | 否 | 全局会话参数、退出/返回关键词与提示文案 |
| `triggers` | `object` | 是 | 入口触发词到起始 `node_id` 的映射 |
| `nodes` | `object` | 是 | 所有交互节点的定义字典，键为唯一 `node_id` |

---

## 三、`settings` 级字段

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `session_ttl_seconds` | `number` | `180` | 会话无操作超时时间（秒，最小 `1.0`），超时后自动结束并释放会话 |
| `max_transitions` | `integer` | `8` | 单次消息触发的最大连续跳转步数（最小 `1`），防止环路配置导致死循环 |
| `max_concurrent_sessions` | `integer` | `1` | 全 Bot 并发上限。各聊天中的菜单会话与后台任务合计计数，模板设置为 `3`。支持热加载，调低后现有会话和任务继续运行 |
| `exit_keywords` | `string[]` | `["退出", "取消", "0"]` | 在 `menu` / `input` 节点中触发主动结束会话的关键词 |
| `back_keywords` | `string[]` | `["返回", "上一级"]` | 在 `menu` / `input` 节点中回退到上一级菜单的关键词 |
| `exit_reply` | `string` | `"已退出菜单。"` | 用户主动退出时回复的文本 |
| `busy_reply` | `string` | `"当前有正在进行的会话，请等待当前会话结束或回复「退出」后再试。"` | 并发名额已满，或同一用户在同一聊天的菜单尚未结束时的提示 |

---

## 四、`triggers` 级字段

- 结构：`{ "<触发词>": "<node_id>" }`，例如 `{"游戏服务": "input_phone"}`。
- 匹配规则：收到他人文本消息时，去掉 `@Bot` 提及与首尾空白后**精确匹配**键名。
- **并发会话**：按聊天 ID 和发送者微信 ID 区分会话，缺少 ID 时使用聊天名和发送者昵称。达到上限后，等现有会话结束、退出、超时，或后台任务结果已处理后释放名额。回复文本以 `@发起者昵称` 开头。

---

## 五、`nodes.<node_id>` 逐级字段

所有节点通过 `type` 区分行为，支持 4 种类型：`menu`、`input`、`command`、`reply`。

> 模板变量：支持模板渲染的文本字段（`title`、`footer`、`text`、`prompt`）可使用 `{key}` 引用当前会话 `state` 中的键值（例如 `{phone}`）；缺失键会原样保留 `{key}`，不会抛错。

### 1. `type: "menu"`（菜单选择节点）

展示选项列表并停留在当前节点，等待发起者回复选项；未命中选项、返回或退出的普通聊天消息直接放行。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `type` | `"menu"` | 是 | 固定值 |
| `text` | `string` | 否 | 自定义完整菜单文本（支持 `{key}`）；设置后优先使用，不再自动拼接 `title`/`items`/`footer` |
| `title` | `string` | 否 | 菜单标题行（支持 `{key}`） |
| `footer` | `string` | 否 | 菜单底部提示行（支持 `{key}`） |
| `items` | `object[]` | 是 | 菜单选项列表 |

`items[]` 每一项的字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `key` | `string` | 是 | 选项序号或主键（如 `"1"`），精确匹配用户输入 |
| `aliases` | `string[]` | 否 | 选项别名列表（如 `["账号登录", "登录"]`），精确匹配用户输入 |
| `label` | `string` | 是 | 自动渲染菜单时显示的文案（渲染为 `<key>. <label>`） |
| `next` | `string` | 是 | 选中后跳转的目标 `node_id` |

### 2. `type: "input"`（用户输入采集节点）

发送提示语并等待发起者下一条文本输入，校验通过后写入会话 `state[field]` 并跳转到 `next`；其他成员的消息直接放行。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `type` | `"input"` | 是 | 固定值 |
| `prompt` | `string` | 是 | 向用户发出的输入提示文本（支持 `{key}`，如 `{phone}`） |
| `field` | `string` | 是 | 将用户输入保存到 `session.state` 时使用的键名（如 `"phone"`、`"captcha"`） |
| `pattern` | `string` | 否 | Python 正则表达式（使用 `re.fullmatch` 校验），留空则不校验格式 |
| `invalid_reply` | `string` | 否 | 正则校验失败时回复的提示语；默认 `"输入格式不正确，请重新输入或回复「退出」取消。"` |
| `next` | `string` | 是 | 采集成功后跳转的目标 `node_id` |

### 3. `type: "command"`（Python 命令执行与返回值路由节点）

调用 `MenuHandlerRegistry` 中已注册的 Python 方法，将返回值归一化为 `outcome` 后按 `on_return` 跳转到下一个节点。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `type` | `"command"` | 是 | 固定值 |
| `handler` | `string` | 是 | 已注册的 Python 命令名（白名单匹配，未注册将安全报错并结束会话） |
| `params` | `object` | 否 | 透传给 `ctx.params` 的静态参数字典 |
| `on_return` | `object` | 否 | `{ "<outcome>": "<node_id>" }` 返回值路由表；支持 `"*"` 作为未命中时的兜底路由；未匹配或值为空/非字符串时结束会话 |
| `keep_session` | `boolean` | 否 | 默认 `false`；当 `on_return` 未命中下一跳时，设为 `true` 可保留会话不立即清除 |

返回值归一化规则：
- `CommandResult(outcome, reply, data)`：将 `data` 合并入 `session.state`，若 `reply` 非空先发送给用户，再用 `outcome` 查 `on_return`。
- `str`：直接作为 `outcome`（不自动当作回复发到群里）。
- `bool`：转为 `"true"` / `"false"`。
- `None`：转为 `"default"`。

### 4. `type: "reply"`（静态/模板文本回复节点）

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `type` | `"reply"` | 是 | 固定值 |
| `text` | `string` | 是 | 要发送的回复文本（支持 `{key}` 替换 `session.state`） |
| `next` | `string` | 否 | 回复后可选跳转的目标 `node_id`；不填则结束当前会话 |

---

## 六、已注册的 Python 命令（`handler`）清单

### 1. 账号登录服务命令（`src/bot/enforce_account.py`）

网络登录命令固定使用 `--http` 直连真实线上接口，所有回复均脱敏（不输出 `AccessToken`）。

本地命中缓存凭证时直接调用 `game-login --account <phone> --http`（与 `EnforceCli` 一站式 `login` 策略一致，不再额外请求账号服 `login-token`）；若游戏服返回鉴权失效（`requiresPhoneReauth: true` 或退出码 `2`，CLI 已自动清空失效 Token），会自动转入短信验证码登录流程；若因网络、维护等非鉴权原因失败，则保留本地凭证并报错结束，不触发发短信。短信登录成功后同样调用 `game-login` 在业务菜单前展示角色昵称、等级、公会、战力和当前／最大体力（若此时暂时拉不到角色信息仍可进入业务菜单）。

业务菜单第 2 项「刷图」接收「关卡编号 次数」，例如 `69 2`。只填 `69` 时省略 `--runs`，由 CLI 按当前体力除以 5 向下取整。Bot 用 `battle-chapters` 验证关卡后，在后台执行 `batch-combat --account <phone> --http --chapter <id>`，并将完成次数和剩余体力回报到发起会话的聊天。

并发刷图使用各自的临时 CLI 会话文件。同一游戏账号正在刷图时，其它菜单会话暂不能通过该账号登录或再启动刷图。

游戏菜单导出、截图统计和手动编辑更新同一个 Excel 时，会按工作簿路径串行读取、修改和替换。截图识别、CLI 请求和微信发送都在锁外。

| `handler` 名称 | 读取的 `state` | 调用的 `EnforceCli` 命令 | 可能的 `outcome` 返回值 | 写入 `state` / 行为说明 |
| --- | --- | --- | --- | --- |
| `account.check_status` | `phone` | `status --phone <phone>` | `has_token`：本地已有缓存 Token<br>`need_sms`：无缓存或需手机验证<br>`error`：CLI 缺失或执行异常 | 纯本地只读检查；`has_token` 时提取缓存账号昵称/UID（不含 Token）；`error` 时附带错误提示 |
| `account.login_token` | `phone` | `game-login --account <phone> --http` | `logged_in`：本地凭证直连游戏服成功<br>`need_sms`：游戏服鉴权失效（`requiresPhoneReauth: true` 或退出码 `2`，CLI 已清空本地 Token），自动回退短信登录<br>`error`：账号正在刷图或网络/维护等非鉴权失败（保留本地凭证，不发短信） | `logged_in` 时写入 `uid`、`nick_name`、`display_name`、`role_name` 并回复角色资料，可跳转至业务菜单 |
| `account.send_sms` | `phone` | `send-sms --phone <phone> --http` | `sent`：短信发送成功<br>`rate_limited`：错误码 `20021` 次数超限<br>`error`：其他发送失败 | `rate_limited` / `error` 时附带提示文案 |
| `account.login_phone` | `phone`、`captcha` | `login-phone --phone <phone> --captcha <captcha> --http` | `logged_in`：登录成功且已实名<br>`need_realname`：返回 `requiresRealName: true`（不提供实名服务，直接告知并结束）<br>`captcha_invalid`：错误码 `20022` 验证码无效/过期<br>`rate_limited`：错误码 `20021` 次数超限<br>`error`：其他登录失败 | `logged_in` 时写入 `uid`、`nick_name`、`display_name` 并回复含昵称的成功文案；`captcha_invalid` 可在 `on_return` 配回 `input_captcha` 重输 |
| `game.guild_report` | `phone` | `guild-report --account <phone> --http` | `ok`：成功写入 `mm-dd.xlsx`（工作表名为工会名）并按群 Excel 策略回发<br>`need_reauth`：退出码 `2` 或 `requiresPhoneReauth: true`<br>`empty`：返回数据为空<br>`error`：未加入公会（`code=455`）、接口失败或发文件失败 | 与 `GuildExcelFlow` 共享 `data/guild_excel/workbooks/` 目录；战力按 `m`、魔物得分按 `m/b/t` 格式化，同名工会表覆盖更新，支持 `guild_excel_min_sheets` / `guild_excel_target_chat` |
| `game.daily_mission` | `phone`、`role_name` | `daily-mission --account <phone> --http` | `ok`：全部已执行步骤成功（含因无可领奖励或游猎券不足而跳过）<br>`need_reauth`：退出码 `2` 或 `requiresPhoneReauth: true`<br>`error`：账号正在刷图、部分步骤失败或接口异常 | 汇总每步结果（领取挂机收益、快速游猎、查询可加入公会、查询全部公会）与快速游猎券变化并回复 |
| `game.ichiban_info` | `phone`、`role_name` | `ichiban-info --account <phone> --http` | `ok`：全部奖池查询成功（进入 `input_ichiban_watch` 提示指定监听 `box_id`）<br>`need_reauth`：退出码 `2` 或 `requiresPhoneReauth: true`<br>`error`：账号正在刷图、未找到夺宝活动、部分奖池失败或接口异常 | 汇总各奖池物品名、余量、当前箱号/总箱数及清箱/单抽/满箱所需钻石，并将基线快照写入 `state` |
| `game.ichiban_watch` | `phone`、`ichiban_watch_box_ids`、`ichiban_snapshots` | 后台每 2～4 秒随机轮询 `ichiban-info --account <phone> --http --box-ids <csv>` | `retry`：输入的 `box_id` 格式非法<br>`error`：缺少已登录账号 | 持续监听 10 分钟，指定 `box` 数据变化时立即推流提醒当前余量与清箱成本；到期自动结束并通知；监听期间可回复 `取消监听`/`取消`/`停止`/`退出`/`0` 提前取消 |

### 2. 内置示例命令（`src/bot/menu_handlers.py`）

| `handler` 名称 | 读取的 `params` / `state` | 可能的 `outcome` 返回值 | 说明 |
| --- | --- | --- | --- |
| `demo.check_service` | `params.service`（默认 `"game"`）、`params.simulate`（默认 `"ok"`） | `params.simulate` 的值（如 `"ok"` / `"degraded"`） | 示例命令：将 `service`、`status` 写入 `state` |
| `demo.service_ready` | `state.service` | `"done"` | 示例命令：回复服务正常文案 |
| `demo.service_fallback` | `state.service` | `"done"` | 示例命令：回复服务降级文案 |

---

## 七、当前「游戏服务」账号登录与业务菜单流转图

```mermaid
flowchart TD
    T["触发词: 游戏服务"] --> P["input: input_phone (state.phone)"]
    P --> S["command: account.check_status"]
    S -->|has_token| LT["command: account.login_token (直连 game-login --http)"]
    S -->|need_sms| SMS["command: account.send_sms (--http)"]
    LT -->|logged_in| BM["回复登录结果与游戏角色资料 -> menu: business_menu"]
    LT -->|need_sms| SMS
    LT -->|error| END2["保留本地凭证并回复失败原因 -> 结束"]
    SMS -->|sent| C["input: input_captcha (state.captcha)"]
    SMS -->|rate_limited / error| END3["回复失败原因 -> 结束"]
    C --> LP["command: account.login_phone (--http)"]
    LP -->|logged_in| BM
    LP -->|need_realname| END5["告知暂不提供实名服务 -> 结束"]
    LP -->|captcha_invalid| C
    LP -->|rate_limited / error| END6["回复失败原因 -> 结束"]
    BM -->|"1 / 工会魔物信息获取"| GR["command: game.guild_report (--http) -> 回到业务菜单（凭证失效则结束）"]
    GR --> BM
    BM -->|"2 / 刷图(指定关卡) -高危封号"| FI["输入关卡编号与可选次数"]
    FI --> FC["校验 6 分钟关卡 -> 后台执行 batch-combat -> 回报结果"]
    BM -->|"3 / 清理每日任务-小号稳定性测试"| DM["command: game.daily_mission (--http) -> 回报步骤与游猎券结果 -> 回到业务菜单"]
    DM --> BM
    BM -->|"4 / 获取夺宝数据"| IB["command: game.ichiban_info (--http) -> 回报各奖池余量与钻石成本"]
    IB -->|ok| IWI["input: input_ichiban_watch (输入 box_id，多个逗号分隔；返回可回业务菜单)"]
    IWI --> IWC["command: game.ichiban_watch -> 后台 2~4s 随机轮询 10 分钟，变化即提醒，可发取消监听"]
    IB -->|error| BM
    BM -->|"5 / 结束会话"| EEND["reply: reply_end_session -> 结束"]
```

---

## 八、新增自定义命令步骤

1. 在 `src/bot/menu_handlers.py`（或独立模块再由 `build_default_registry()` 调用）注册 Python 处理函数：
   ```python
   def my_cmd(ctx: MenuContext) -> CommandResult:
       return CommandResult(outcome="ok", reply="处理完成", data={"k": "v"})

   registry.register("game.my_cmd", my_cmd)
   ```
2. 在 `data/menu_config.json` 的 `nodes` 中添加 `type: "command"` 节点并通过 `on_return` 编排下一跳，保存后自动热加载生效。
