# 南林课表与考试日历

将南京林业大学课表转换为标准 iCalendar 文件。已有订阅可以继续使用原地址。

## GitHub Actions 模式（公开订阅）

GitHub Actions 定时运行脚本，登录教务系统，拉取整学期课表，生成：

- `public/calendar.ics`：给 Apple 日历订阅
- `data/timetable.json`：便于排查和后续扩展
- `data/term-summary.json`：供其他项目读取的学期与结课日期摘要

## 本地运行

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env
python scripts/sync_calendar.py
```

编辑 `.env` 时注意：

- `JW_USERNAME`：学号
- `JW_PASSWORD`：统一身份认证密码（自动登录仍需学校允许；验证码或多因素认证需要本人处理）
- `AUTO_TERM`：设为 `true` 时优先使用强智教学周接口。在浏览器模式下，查询失败时改从融合门户读取学期与首周日期。未设置开关且已有学期与首周两个手动值时，兼容旧配置继续使用手动模式；其他情况默认为自动。
- `JW_SEMESTER`、`TERM_FIRST_MONDAY`：仅当 `AUTO_TERM=false` 时一起填写，例如 `2026-2027-1` 和 `2026-08-31`。
- `SHOW_CREDITS`：开启后，仅在源数据有有效学分时写入描述。
- `ENABLE_REMINDERS`：默认关闭。开启后用 `REMINDER_FIRST_MINUTES`（默认 30）和可选的 `REMINDER_SECOND_MINUTES` 配置提前分钟数。第一次应早于第二次。
- `EXCLUDE_DATES`：不上课日期，支持单日和范围，例如 `2026-04-04..2026-04-06,2026-05-01..2026-05-05`。
- `MAKEUP_DATES`：学校补课/照常上课日期，这些日期即使在法定假期里也不会跳过。
- `MAKEUP_DAY_MAP`：按另一日期课表补课，例如 `2026-05-09=2026-05-04` 表示 5 月 9 日按 5 月 4 日课表生成。
- `AUTO_EXCLUDE_HOLIDAYS`：是否自动从外部 `.ics` 假期日历跳过法定节假日，默认 `true`。
- `HOLIDAY_ICS_URLS`：外部假期日历地址，不填时默认使用 YangH9/ChinaCalendar 的法定节假日时间段版本。
- `INCLUDE_EXAMS`：是否尝试把考试安排加入日历，默认 `false`。

`.env` 已被 `.gitignore` 忽略，不要提交。

不登录教务系统也可以先验证 iCalendar 生成：

```bash
JW_USERNAME=demo JW_PASSWORD=demo AUTO_TERM=false JW_SEMESTER=2025-2026-2 TERM_FIRST_MONDAY=2026-03-02 \
AUTO_EXCLUDE_HOLIDAYS=false python scripts/sync_calendar.py --raw-json examples/sample-qz-app.json \
  --output-ics /tmp/njfu-calendar.ics --output-json /tmp/njfu-timetable.json
```

## GitHub Actions 配置

在仓库的 Settings 中配置：

Secrets:

- `JW_USERNAME`
- `JW_PASSWORD`
- `CLASH_CONFIG_YAML`，可选。完整的 Mihomo/Clash YAML 配置，优先使用。
- `CLASH_SUBSCRIPTION_URL`，可选。仅在未配置 `CLASH_CONFIG_YAML` 时使用的订阅地址。

Variables:

- `TERM_FIRST_MONDAY`，可选，例如 `2026-08-31`
- `JW_SEMESTER`，可选，例如 `2026-2027-1`
- `AUTO_TERM`，设为 `true` 时自动识别学期；未设置时兼容已有的两个手动值
- `SHOW_CREDITS`，默认 `false`
- `ENABLE_REMINDERS`，默认 `false`
- `REMINDER_FIRST_MINUTES`、`REMINDER_SECOND_MINUTES`，开启提醒后使用；第二次可留空
- `TERM_WEEKS`，默认 `20`
- `CALENDAR_NAME`，默认 `南林课表`
- `JW_BASE_URL`，默认 `https://jwxt.njfu.edu.cn`
- `CALENDAR_REFRESH_INTERVAL`，写入 `.ics` 的建议刷新周期，默认 `PT6H`
- `EXCLUDE_DATES`，法定节假日或学校临时停课日期，例如 `2026-04-04..2026-04-06,2026-05-01..2026-05-05,2026-06-19`
- `MAKEUP_DATES`，学校补课/照常上课日期，例如 `2026-05-04`
- `MAKEUP_DAY_MAP`，补课日期映射，例如 `2026-05-09=2026-05-04`
- `AUTO_EXCLUDE_HOLIDAYS`，默认 `true`
- `HOLIDAY_ICS_URLS`，外部假期日历地址；不填时默认使用 `https://raw.githubusercontent.com/YangH9/ChinaCalendar/master/cal_holiday_1.ics`
- `INCLUDE_EXAMS`，设为 `true` 后会尝试抓取考试安排页面
- `EXAM_URLS`，可选，考试安排页面地址；不填会尝试强智常见考试安排路径
- `SYNC_ENABLED`，默认 `true`。设为 `false` 后 workflow 会在安装依赖前退出
- `SYNC_UNTIL`，例如 `2026-06-30`。超过该日期后 workflow 会在安装依赖前退出，适合结课后停止主动监控
- `SOFT_FAIL_ON_SOURCE_UNAVAILABLE`，默认 `true`。双源临时不可用且已有日历时保留旧版并跳过提交。设为 `false` 会同时报告运行失败。首次同步无旧日历或需要本人验证时返回失败
- `CALENDAR_OVERRIDES_PATH`，默认 `data/calendar-overrides.json`。用于保留教务系统尚未反映的临时调课；可按课程名和原始开始时间取消、更新或新增单个日历事件。
- `NO_PROXY`，可选。需要绕过代理的域名列表；不要包含南林教务、统一认证、融合门户或课表应用域名，否则工作流会在启动前拒绝执行，避免教务系统请求意外直连。

配置 `CLASH_CONFIG_YAML` 或 `CLASH_SUBSCRIPTION_URL` 后，workflow 会在运行时将配置写入 Runner 临时目录，启动监听 `127.0.0.1:7890` 的 Mihomo。使用含 `proxy-providers` 的完整配置时，workflow 还会确认 provider 已加载节点，再检查出口及强智、门户课表的连通性。出口检测失败或未确认大陆出口时仍会检查学校服务。只要其中一站能经代理正常响应，工作流就会继续同步；代理不可用或目标站不可达时则保留已发布的日历并成功结束，避免重复失败邮件。订阅、节点配置、账号和请求头都不会写入仓库或日志。

工作流文件在 `.github/workflows/sync-calendar.yml`，默认每天北京时间 06:23 同步一次，推送代码和手动运行也会触发同步。

## 更新周期和数据源

这套同步分三层：

- GitHub Actions：每天尝试同步一次，强智不可用时通过同一个浏览器会话读取融合门户。
- GitHub Pages：Actions 生成 `public/calendar.ics` 后提交到仓库，Pages 通常会在几分钟内发布新版文件。
- Apple 日历：iOS/macOS 订阅日历不会实时刷新。`.ics` 里会写入 `REFRESH-INTERVAL:PT6H` 和 `X-PUBLISHED-TTL:PT6H`，但 Apple 可能按自己的节奏刷新，实际可能从几十分钟到数小时不等。

数据源如下：

- 课程：南京林业大学强智教务系统网页课表，备用来源为融合门户「查课表」。
- 法定节假日：外部 iCalendar，默认 `YangH9/ChinaCalendar` 的 `cal_holiday_1.ics`。
- 学校临时停课：手动填 `EXCLUDE_DATES`。
- 学校补课/照常上课：手动填 `MAKEUP_DATES`。
- 期末考试：已预留 `INCLUDE_EXAMS` 和 `EXAM_URLS`，默认关闭。等需要接入考试安排时再开启并校验页面结构。

## 时间规则

南林课表按一节大课生成一个日历事件：

- 01-02 节：08:00-09:40
- 03-04 节：10:00-11:40
- 05-06 节：14:00-15:35
- 07-08 节：15:55-17:30
- 09-10 节：18:30-20:05

默认会从外部 `.ics` 假期日历中读取 `SUMMARY` 含“假期”的全天事件，自动跳过普通课程；`补班` 不会被当成假期过滤。`MAKEUP_DATES` 的优先级更高，适合学校通知“假期中某天补课/照常上课”的情况。`MAKEUP_DAY_MAP` 用来处理“周末按某个工作日/教学日课表补课”的情况，会复制源日期课程到实际补课日期。`EXCLUDE_DATES` 仍然保留给学校临时停课、运动会、考试周停课等校内安排。考试安排不会被这些跳过日期过滤。

## 自动切换与旧日历保护

GitHub Actions 和本地示例配置使用 `JW_PROVIDER=qz_browser`。两个入口共用一次浏览器会话，沿用 `JW_USERNAME` 和 `JW_PASSWORD`。无需上传 Cookie 或设置新 Secret。显式使用旧版 `qz_app`与离线样例不走这条浏览器链路。

1. 优先查强智教学周和网页课表。遇到超时、服务错误、解析失败或空表，尝试融合门户「我的课表」。若强智教学周接口不可用，直接从门户的学期和第一周日期确定当前学期。手动指定学期时必须与门户相符。不会按月份猜测开学日期。
2. 门户按周读取，校验学期、周次、星期、日期与节次。门户周数少于 `TERM_WEEKS` 时不发布。末周可能缺列，若缺失日期原来有课，或同学期原有整周课程消失，则保留旧版。课程数比同一日历本学期旧版减少至少一半时也会暂停更新。请在 Actions 检查原因。
3. 两个来源沿用相同的节次时间、节假日、补课和人工调课规则。门户未提供的教师信息只在旧版课程名称、时间、地点都吻合时沿用。门户备用源只读取课程。开启考试同步且本次未获取考试时，会保留同一日历本学期已有的考试信息。旧考试需要自行核实。公开同步不写入原始考试行或座位号。
4. 双源均失败时不写入日历、课表 JSON 和学期摘要，不执行提交步骤。统一认证明确拒绝或要求本人验证时，停止重复提交密码。下一次按原定时间重新尝试强智。

门户「查课表」按课程块的首末节计算上下课时间。例如按本项目节次表，第 1–2 节对应 08:00–09:40。若同一日历本学期的旧课表有明确的连堂节次，门户把同名、同日、同一开始时间的课缩成了单节，本轮保留整份旧日历，等待强智恢复或门户数据更正。首次出现的单节课仍按单节显示。若学校确实缩短了课程，强智可正常更新。

## 下学期继续使用

订阅链接不需要换。自动学期模式会在学校接口公布新学期后切换；学期切换失败时需到 Actions 查看原因。若使用手动模式，每学期开学前在 GitHub 仓库 Settings -> Secrets and variables -> Actions -> Variables 检查：

- `SYNC_ENABLED`
- `JW_SEMESTER`
- `TERM_FIRST_MONDAY`
- `TERM_WEEKS`
- `EXCLUDE_DATES`
- `MAKEUP_DATES`
- `MAKEUP_DAY_MAP`
- `SYNC_UNTIL`

Apple 日历仍然订阅同一个 `.ics` 地址，GitHub Actions 重新生成文件后会自动刷新。

## 课表数据摘要契约

成功同步后生成 `data/term-summary.json`（schema_version 1），字段包括 `generated_at`（UTC）、`semester`、`first_monday`、`last_class_date`、`term_source`、`timetable_source`。`term_source` 为 `school_reported` 或 `manual`；`timetable_source` 为 `school_web`、`school_portal`、`school_app_api` 或离线测试用的 `fixture`。`confidence.term` 为 `reported` 或 `configured`，`confidence.last_class_date` 为 `derived`；`has_manual_adjustments` 表示事件包含人工调整。`last_class_date` 是生成的课程事件中最晚的上课日期，`last_class_date_basis` 固定为 `latest_generated_course_event`；它只可作为成绩监控关注期的辅助信息，**不是考试日期**。学校源不可用时摘要和订阅文件一起保留旧版，消费方应检查生成时间、学期和来源可信度。

## 认证验证边界

已在新庄校区已登录的融合门户课表页核对周次、日期和课程块结构。选用「查课表」，因为「我的日程」月视图显示的下课时间可能只覆盖第一节，部分日期也有偏差。学校原生 ICS 地址能否脱离门户登录态持续刷新尚未确认。离线测试覆盖两个站点间的切换。GitHub Runner 的全新浏览器会话可能需要本人验证，仍需线上验收。其他校区尚未实测。

## 发布订阅地址

最简单的方式是开启 GitHub Pages：

1. 进入仓库 Settings -> Pages。
2. Source 选择 `Deploy from a branch`。
3. Branch 选择 `main`，目录选择 `/ (root)`。
4. 保存后等待 Pages 部署完成。

之后 Apple 日历订阅地址类似：

```text
https://<你的 GitHub 用户名>.github.io/<仓库名>/public/calendar.ics
```

在 iPhone 上：设置 -> 日历 -> 账户 -> 添加账户 -> 其他 -> 添加已订阅的日历。

在 Mac 上：日历 App -> 文件 -> 新建日历订阅。

## 重要说明

生成的 `.ics` 只包含课程名、上课时间、地点、教师，不包含密码。  
如果仓库或 GitHub Pages 是公开的，课程地点和时间也会公开。介意隐私时，请使用私有托管或难猜路径。

南京林业大学网页登录入口会跳统一认证。本项目默认使用 Playwright 无头浏览器模拟真实网页登录，再解析网页课表生成订阅日历。
