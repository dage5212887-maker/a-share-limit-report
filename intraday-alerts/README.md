# 不唤醒AI的盘中预警

独立Python程序每5分钟调用现有私有站点，不调用任何模型。复用盘后观察池、当前30日新高/成交额/100%默认回撤等用户设置、实时数据源、三级信号、检查点和PushPlus去重；不下载日K，也不修改选股公式。正式预警依然由站点产生，GitHub不持有PushPlus Token或行情密钥。

## 当前交付与激活边界

站点新增 `POST /api/alerts/external-drive {"mode":"shadow"|"live"}`。shadow使用隔离的预警记录和检查点、共享行情缓存及限流，不发送通知、不修改正式预警记录。正式执行默认关闭，另有 `POST /api/alerts/external-config {"enabled":true|false}` 开关。`GET /api/alerts/status` 的 `external` 返回实际保存进度、模拟结果和配置；原AI定时任务继续暂停。

GitHub仓库新增目录 `intraday-alerts/`，程序不需要第三方Python依赖。此处的YAML是可安装工作流；只有放到默认分支的 `.github/workflows/intraday-alerts.yml` 后GitHub才识别。新分支/草稿PR不等于已部署定时任务。

## 配置步骤

1. 保留原报告文件；合并新增程序及工作流。
2. 在仓库 Settings → Secrets and variables → Actions 添加私有站点支持的服务访问凭据 `ASHARE_SITE_SERVICE_TOKEN`（Secret）。先用站点所有者账号打开私有预警页，展开「独立程序开关」，点击「复制站点访问密钥」，直接粘贴到GitHub的Secret框。只在主动点击时读取，不在页面正文、状态接口或聊天显示；未登录、其他账号、仅服务访问和跨站请求均不可复制。不能使用GitHub Token或PushPlus Token代替。凭据只允许请求指定站点，禁止放进代码、日志、聊天、报告或GitHub变量。保持站点仅所有者可见；不为调度改成公开站点。
3. 添加变量 `ASHARE_EXTERNAL_ENABLED=true`、`ASHARE_ALERT_MODE=shadow`。手动运行preflight验证实际访问，再运行shadow并读回 `external.lastRun`；preflight可在盘后只读验证访问；shadow/live只有真实交易时段才扫描，休市/午休跳过。非交易时段成功跳过不等于完成行情与通知验证。
4. 核对模拟扫描覆盖数、真实行情完整性、`historyDownloads:0`、正式历史未改、通知未发送。核验后开启站点独立正式执行开关，再将 `ASHARE_ALERT_MODE=live`。保留同股同日同级的生产去重记录。
5. 停止时先设置 `ASHARE_EXTERNAL_ENABLED=false`，并关闭站点external-config开关；已在运行的作业须取消。不要恢复原AI定时任务。

当前连接的GitHub集成读取Actions密钥及管理设置返回HTTP403。代码写权限不代表可以配置Actions密钥；需由仓库所有者在GitHub页面完成或补充对应权限。未配置并跑通之前，不能声称已接通后台。

## 运行行为及限制

- GitHub schedule使用UTC，上述表达式对应北京时间工作日09:30–11:30、13:00–15:00，每5分钟；真实交易日再由站点日历核验。延迟触发若已到午休/收市，程序不补扫。
- GitHub Actions定时可能延迟或跳过，不能保证整点或秒级预警。公开仓库长期无活动时定时可能被GitHub禁用，必须监测最近执行时间。独立程序不消耗Codex模型额度，但行情接口、站点和GitHub各自的使用限制仍适用。
- 240秒预算、单工作流并发保护、后台原有lease和逐批检查点；429/5xx有限重试并遵守Retry-After，busy遵守retryAt。请求超时后不盲目重发POST，留给下一轮恢复。交易日/预计算未就绪时阻断，不触发历史采集。
- 生产状态完整保留；模拟状态独立。行情缓存、源排队/退避和必要报价元数据可共享。done只说明遍历结束，health=degraded/blocked仍表示所需行情缺失。公开日志仅输出汇总，不输出股票名单、凭据或供应商响应正文，不上传报告/数据制品。
- 模拟信号不计入生产最高提醒级别。上线时不补发模拟信号、过期信号或测试通知。PushPlus受理不代表手机已经送达。

## 本地验证

```
python3 scripts/test-intraday-runner.py
npm run test:alerts
```

工作流仓库对应 `python3 intraday-alerts/test-intraday-runner.py`。离线测试使用显式样本，不伪造真实触发或手机送达证明。

程序或工作流配置合并到main时，push事件只运行preflight和离线测试，不运行扫描或通知。手动workflow_dispatch也可在未启用定时变量时运行；定时schedule仍须ASHARE_EXTERNAL_ENABLED=true。测试文件名含连字符，必须直接运行，不能依赖unittest自动发现。

五分钟优化：站点冷却与GitHub cron同步为300秒；Python单次循环预算240秒、作业超时5分钟，保留读回时间，未完成轮次保存检查点后等待下一次调度。每轮报价批量排序仅改变优先级，不排除任何股票；分时请求仍为3并发且保持原源限流。完成的单股事件在保存、去重后及时推送。15分钟均线缓存仅在完整K线终点、前收和复权锚点及交易日历一致时复用。模拟开关与正式预警开关保留。
