# Work Trail · 工作轨迹记录器

> 走神了、被打断了、开完会回来——**刚才在干什么、干到哪一步了？**
> Work Trail 在后台静默记下你用过的窗口，在你需要的那一刻用一句话帮你"读档"。

一个 Windows 后台小工具：每秒看一眼前台窗口，只记**进程名、窗口标题和停留时长**，存在本机 SQLite 里。它会：

- **离开电脑回来时**，告诉你离开前在做哪件正事（"在 VS Code 写 report.py 40 分钟，被会议打断"）；
- **慢慢滑进 B 站、微信时**，温和地拉你一把，只拉一次；
- **反复被打断时**，劝你别硬撑，然后自己安静一小时；
- 用过几天后，长出一份**只属于你的画像**：你的黄金专注时段、哪个软件是你的"死穴"、哪个其实是你的生产工具——同一套规则，在不同人的电脑上长出不同的性格。

**零第三方依赖**：只要 Python 3.10+，不用 `pip install`。

---

## 长什么样

> 以下截图全部是**虚构的演示数据**（`python tracker.py ui --demo`、`python assistant.py nudge --demo 3`）。

**提醒**：屏幕右下角一条静音的系统通知，不抢焦点，几秒后自动收进通知中心。

<p align="center">
  <img src="docs/images/toast.png" alt="Work Trail 的系统通知：心流护卫提醒" width="460">
</p>

**工作台**：点通知或开始菜单里的"Work Trail"打开，只在本机运行。读档台告诉你这条提醒为什么出现、断点在哪，一键"回到断点"。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/workbench-dark.png">
  <img src="docs/images/workbench-light.png" alt="Work Trail 工作台：读档台、今日四格、往期提醒">
</picture>

---

## 隐私承诺

隐私是这个项目的第一原则。

- **只记进程名和窗口标题**，不截图、不 OCR、不读剪贴板、不记键盘输入。
- **数据全在本地**：`timeline.db`、画像 `profile.json`、提醒档案全部存在项目目录里，并且都在 `.gitignore` 里。
- **无痕窗口不落盘**：Edge InPrivate、Firefox 隐私浏览等窗口的标题直接写成 `[隐私窗口]`；你也可以在 `.env` 里配置敏感词（`WORKTRAIL_REDACT_KEYWORDS`），命中的标题同样不落盘。
  - ⚠️ Chrome 的无痕窗口标题和普通窗口一样，识别不了，需要的话请加敏感词。
- **聊天窗口标题永不上传**：微信等聊天软件的标题往往是联系人名，发给大模型的只有"微信 ·（聊天窗口，标题不上传）"。
- **不配 API Key 也能完整使用**：所有提醒退回本地模板，什么都不上传。配了 DeepSeek Key 时，只在真要出声的那一刻发送一小段经过脱敏的上下文，让它写一句话。

---

## 快速开始

**系统要求**：Windows 10 / 11，Python 3.10+（建议 [python.org](https://www.python.org/downloads/) 安装版）。

```powershell
git clone https://github.com/Coutinhonb/Work-Trail.git
cd Work-Trail
```

（可选）配置 DeepSeek，让提醒更像人话：

```powershell
copy .env.example .env
```

然后在 `.env` 里填上 `DEEPSEEK_API_KEY=`。不填也完全可以用。

在后台启动记录器：

```powershell
python tracker.py start
```

一键自检（状态、大模型连通、防社死、试弹一条通知）：

```powershell
python tracker.py doctor
```

开机自启（静默、无窗口）：

```powershell
python tracker.py install
```

之后就不用管它了。提醒会以**静音、不抢焦点、几秒后自动收起**的系统通知出现；点通知或开始菜单里的"Work Trail"可以打开本机工作台。

---

## 提醒分级：L0–L4

| 级别 | 什么时候 | 做什么 |
| --- | --- | --- |
| **L0 静默** | 默认 | 只记录，不出声 |
| **L1 归来唤醒** | 离开电脑 ≥10 分钟后回来，离开前有一件 ≥10 分钟的正事 | 一句话"读档" |
| **L2 防漂** | 人在电脑前，从正事里滑出去 ≥15 分钟，大半时间在分心目标里，此刻还在 | 温和拉回一次 |
| **L3 心流护卫** | 进了画像证明的"死穴"满 5 分钟，且正处在黄金时段或刚专注了 ≥30 分钟 | 短引信提醒 |
| **L4 认知熔断** | 40 分钟内被拉走又回来 ≥3 次；或提醒过了 15 分钟还没回去 | 说一句"别硬撑"或干脆不说，静音 1 小时 |

另外还有一组"出声闸门"：两次提醒至少隔 15 分钟；全屏、放映、开会（麦克风/摄像头在用）时不出声；画像里证明"被拉走后总能回来"的软件（比如用微信对接工作的人的微信）自动豁免。

每条规则的完整条件和例子见 **[docs/触发逻辑.md](docs/触发逻辑.md)**。

在 `.env` 里用 `WORKTRAIL_LEVELS=1,2,3,4` 开关各级；写 `0` 只记录、不提醒。

---

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `python tracker.py start` / `stop` / `status` | 后台启动 / 停止 / 查看状态 |
| `python tracker.py doctor` | 一键自检 |
| `python tracker.py install` / `uninstall` | 开机自启 / 停止并取消自启（数据保留） |
| `python tracker.py ui` | 打开工作台（加 `--demo` 看虚构的演示数据） |
| `python tracker.py show` | 打印原始时间线 |
| `python insights.py recall` | 我刚才在干嘛？ |
| `python canvas.py today` | 今日切片：任务归总日报 + AI 点评 |
| `python habits.py build` / `show` | 生成 / 查看长期画像（记录满 3 个有效工作日后才有结论） |
| `python assistant.py last` | 看最近几条提醒 |
| `python assistant.py nudge --demo 2 --offline` | 用虚构数据演示一条 L2 提醒（也可以是 3、4） |

---

## 工作台

点通知、开始菜单"Work Trail"或 `python tracker.py ui` 打开一个**只在本机**的网页：

- **读档台**：这条提醒说了什么、为什么提醒、断点在哪，一键"回到断点"切回那个窗口；
- **今日四格**：专注时长（和"平时"比）、被打断次数、离开时长、提醒条数；
- **往期提醒**和反馈（准 / 不准 / 打扰我了）；
- **一键静音**：30 分钟 / 1 小时 / 今天别提醒。

工作台带本机令牌、检查 Host 和 Origin，其他网站够不到它；没人访问时 CPU 为 0。

---

## 项目结构

| 文件 | 作用 |
| --- | --- |
| `tracker.py` | 记录器主程序：采集、防抖、写库、回归检测、启停与自检 |
| `levels.py` | L2–L4 分级提醒判定器 |
| `assistant.py` | 唤醒助理：找断点、组织上下文、写一句话、发系统通知 |
| `insights.py` | 专注块聚合、断点识别、只看不动手 |
| `habits.py` | 长期画像：黄金时段、打扰源免疫力、项目关联 |
| `canvas.py` | 今日切片日报 |
| `distractions.py` | 分心目标名单 |
| `quiet.py` | 防社死护栏 |
| `title_rules.py` | 标题清洗与隐私脱敏 |
| `journal.py` / `ui.py` | 提醒档案 / 本机工作台 |
| `llm.py` | DeepSeek 调用（纯标准库） |
| `tests/` | 自动化测试，全部使用虚构数据，不联网、不碰真实数据 |
| `docs/` | 产品思路、问题记录、技术细节、触发逻辑 |

跑测试：

```powershell
python -m unittest discover -s tests
```

---

## 文档

- [docs/01_思路.md](docs/01_思路.md)：从一个痛点开始，每个功能是怎么想到的
- [docs/02_问题与解决思路.md](docs/02_问题与解决思路.md)：开发中的重大瓶颈
- [docs/03_技术细节.md](docs/03_技术细节.md)：每个模块怎么实现、表结构、算法
- [docs/触发逻辑.md](docs/触发逻辑.md)：所有提醒触发规则 + 例子

这个项目是 Vibe Coding 做出来的：`AGENTS.md` 是给 AI 编程助手看的项目宪法。

---

## 已知局限

- 只支持 Windows。
- 只认前台窗口：副屏放视频、前台是代码时看不出来（不截图的代价）。
- Chrome 无痕窗口识别不了，需要自己配敏感词。
- 分心名单、标题清洗规则靠手工维护，欢迎提 PR 补充。
- 系统通知借用 PowerShell 的应用 ID；如果你在系统设置里关掉了 PowerShell 的通知，就收不到提醒（`doctor` 会提示）。

---

## License

[MIT](LICENSE)
