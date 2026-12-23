# 独立定时唤醒现有预警程序

2026-12-23现场记录：GitHub内置schedule多次直到收盘后才创建运行；workflow_dispatch能正常启动同一个程序。程序跨午休运行的修复只对已经启动的会话有效，不能解决首次定时事件不到达。GitHub官方也明确说明schedule可能延迟或丢弃。因此保留原GitHub schedule作为备用，另接一个独立HTTP时钟。旧AI盘中轮询继续暂停。

## 已准备好的运行链路

cron-job.org定时POST → 现有GitHub workflow_dispatch → 只读唤醒检查 → 已有会话则跳过；没有会话则启动原Python程序 → 私有站点原扫描、限流和PushPlus去重。

没有增加股票筛选条件或更改信号，也不下载历史日K。GitHub的scan并发锁保留，防止两个唤醒同时通过检查的竞争。只读preflight使用独立并发组，不被全天正式会话阻塞。异常读取不冒充“已运行”。

## 用户需完成的一次私有配置

这是独立服务，需要本人注册/登录；当前代码不能代替账号配置。不要把任何密钥发进聊天。

1. 登录 https://console.cron-job.org/ 。创建一个任务，名称“趋势跟踪台·自动唤醒”。只保留一个该用途的任务；先检查已有任务，避免重复创建。
2. 在GitHub本人账号创建 **Fine-grained personal access token**：Resource owner选择 `dage5212887-maker`；Only select repositories仅选择 `a-share-limit-report`；Repository permissions仅添加 **Actions: Read and write**（Metadata只读会自动附带）。不需要Contents写权限，也不需要组织管理或全仓库权限。选择可维护的有效期，到期前续期；不要用PushPlus Token、站点访问密钥或开发环境自带凭据代替。
3. cron任务高级HTTP设置：

| 字段 | 值 |
| --- | --- |
| URL | `https://api.github.com/repos/dage5212887-maker/a-share-limit-report/actions/workflows/intraday-alerts.yml/dispatches` |
| 请求方法 | POST |
| 时区 | Asia/Shanghai |
| 星期 | 周一到周五 |
| 小时 | 9、10、11、12、13、14 |
| 分钟 | 0、10、20、30、40、50 |
| 请求头 Accept | `application/vnd.github+json` |
| 请求头 Content-Type | `application/json` |
| 请求头 X-GitHub-Api-Version | `2022-11-28` |
| 请求头 Authorization | `Bearer ` 后紧接本人刚创建的Fine-grained token，只填写在该私有请求头框 |
| 请求内容 | `{"ref":"main","inputs":{"mode":"live","session":"true"}}` |

这每10分钟只检查是否需要启动，不是每次新建一个全天扫描。已有会话时很快跳过；扫描仍按现有5分钟循环。09:00不启动，09:10起可预热；午休会话本地等待、不请求行情；15:01结束。实际交易日和观察池仍由站点核验，节假日不产生真实交易扫描。第三方服务和GitHub执行器也有各自可用性限制，不承诺绝对准时。

4. 不保存HTTP响应正文，不配置额外通知频道（保留股票通知由原PushPlus处理）。通过私有界面的测试执行功能验证。GitHub dispatch返回 **204**只代表已接受启动请求；**401/403**需检查Token归属、仓库选择、Actions写权限和到期日期；**404**核对仓库/工作流；**422**核对请求内容。不能绕过权限错误。
5. 必须再核对GitHub Actions出现此次workflow_dispatch运行，以及站点`external.lastRun`和持续跟踪池`lastRun`确实更新。若已有会话，唤醒检查应显示existing market session并跳过scan；这代表防重复生效，不能当成新扫描完成。
6. 保存后至少观察一次由cron-job.org**自行到点触发**的执行历史（计划时间、实际时间、HTTP状态），再对照GitHub运行和站点落库时间。手动测试、代码测试、配置保存均不能证明自动定时已经跑通。

## 暂停

关闭独立cron任务，同时关闭站点独立正式执行开关。保留Github备用schedule时还需将`ASHARE_EXTERNAL_ENABLED`置为false；已运行的market session要取消。暂停不删除股票池、预警历史或PushPlus配置。

## 模板和验证

`independent-wake.template.json`是按cron-job.org公开REST文档准备的**未启用**模板，仅供私有配置或API导入。模板不含有效凭据；不要把填完密钥的副本提交到仓库。模板未安装进第三方账号，不能声称调度已接通。

离线验证：`python3 scripts/test-intraday-wake.py`。实际GitHub中的路径为`intraday-alerts/test-intraday-wake.py`。测试覆盖已有会话防重、旧会话兼容、并发启动、周末/时段、午间恢复、权限错误脱敏和重定向拒绝。

官方依据：

- https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule
- https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event
- https://docs.cron-job.org/rest-api.html
