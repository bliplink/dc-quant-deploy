# Common 主快照自动归档

## 2026 年 12 月 20 日 · WAL 自动回收核验

Mac 模拟盘 `mac-demo-20261219-100337` 的 Order 与 Trade 均采用分段日志。巡检时服务仍运行 12 月 19 日版本。下表前三项说明原有机制，最后一项是下次部署的候选功能。现役环境未更新。

| 动作 | 触发条件 | 运维核验 |
| --- | --- | --- |
| 当前轮分段 | 单段达到 256 MiB 后，在下一次完整批次边界打开新段 | 首段仍叫 `business.wal`，后续文件名是从原点算起的字节偏移。主备可以有不同分段边界，核对拼接后的已提交字节 |
| 退役 WAL 回收 | 单分区本轮累计达到 4 GiB，即 8 GiB 审计上限的一半时，符合条件的严格备节点发起原有见证交接。故障切换也可能形成可回收的旧轮 | 逐一核验旧轮隔离、原始双侧提交证明、已安装的双签检查点及两份可读压缩历史，回收本节点冗余原件。核对 `COMMON_RETIRED_STRICT_RAW_WAL_COMPACTED` 和对应分区、轮次的文件状态 |
| 旧快照压缩与过期 | 本机定时任务每 10 分钟检查符合保护条件的旧快照，保留期 48 小时 | 查看本次部署对应的 `opentradingcore-snapshot-archive@…-ready.service` 日志。此定时任务不处理 WAL |
| 退役压缩 WAL 到期 | 默认至少保存 48 小时。只处理通过下述各项校验的严格双副本历史 | 分别核对 A、B 的 `COMMON_RETIRED_STRICT_ARCHIVE_EXPIRED`、分区和释放字节。清理阻塞时不得凭文件时间强删 |

### 下次部署的保留期

在部署仓库的 [WAL 配置文件](../config/simulation-common/wal-retention.properties) 中设置 `common.strict.wal.archiveRetentionHours=48`。保留七天时把值改为 `168`。按小时填写正整数，零、负数、重复键、非数字和毫秒换算越界会阻止配置生成。Mac 与 Linux 新安装读取同一配置，按一次读取的结果生成 Order 和 Trade 各两份正式运行配置。修改仓库文件不会热更新正在运行的进程。

保留期从压缩文件最后写入时间算起。48 小时是允许回收的最早时间，不能据此推算磁盘占用硬上限。两侧后台各自清理自己的文件，每个分区每轮最多清一份旧归档。严格模式还须满足以下条件。

1. 旧轮已隔离，两侧原始提交水位及摘要一致，原双签检查点和两份已安装镜像可独立验证。原始 WAL 与残留分段都已回收，提交索引精简已完成。
2. 当前分区处于严格双副本 READY，物理提交可核验。清理期间清单、对端租约、角色均须保持有效，分区没有隔离标记。
3. 持久消费者均已写入后继轮次，清理前再次核对。进度未知、停留在旧轮、倒退或超前时不删。未绑定消费者校验时不执行到期删除。
4. 仍在读取或导出的文件受锁保护。回收前复核完整解压流、原始签名摘要、文件身份及授权。只删除核验过的本地压缩文件，同步目录。校验失败由后台重试。

异步模式、涉及单副本补偿的历史、未完成的恢复和无法证明安全的文件继续保留。过期后无法在本机从被删轮次逐条回放。查询该历史须明确失败，不能静默跳到新轮次。交易账本、客户历史、当前日志、签名与检查点不在删除范围。快照定时任务的保留参数与本配置分开。

### 订单和资金进度校验

Order 和 Trade 仅在启用二进制投影时绑定回收条件。两者都用一个只读查询，按分区核对投影水位及其实际事件，且旧轮事件最小序号为 1、最大序号和总数都等于原认证提交序号。依赖投影表的分区、轮次、序号唯一约束。Trade 还要求 `dc_trade_financial_readmodel_cursor` 指向确实存在的后继轮次事件，且不超过投影水位。查询超时、无法获取数据库连接、读未提交或进度不符时继续保留。增加新的持久 WAL 消费者时，须将其进度纳入对应服务的最小水位。

若空间一直未释放，先区分当前轮原件、已退役原件、压缩归档与数据库文件。核对两侧的同一分区、当前轮次、保留期、投影事件数与资金读取进度。只有满足保留条件的退役归档才应出现到期日志。未见到期日志不能单独证明回收故障。不要通过手工改水位、改文件时间或删日志来催促回收。

### 候选版本验证范围

- Common `f656526`，Order `2700f04`，Trade `2f82f5a`。Mac 离线构建使用的 Common SHA-256 为 `5bc68943baabfb05bb1b27f73ee96734de4fd8e65aaf512a42b7f1c25fde7ff6`。其他平台构建需校验各自实际打包的 Common。
- 早期候选的 P128 在首次申请被推迟后等待完整轮询而超时。修复只调整再次调度顺序，保留其他分区的轮询机会和待复制数据优先级。专项连续三轮及最终候选均在原 30 秒窗口内进入指定阶段。
- 最终候选完成 375 项 Common 安全检查、27 项进程故障测试和 256 分区回归核验。到期场景使用独立目录内的 49 小时文件时间模拟，消费者落后时两份压缩文件均保留，追平后两侧分别清理。随后双进程冷重启，从原检查点重放并取得新双副本确认。另验证 168 小时的配置会保留该文件。
- 共享库 52 项、Order 263 项、Trade 293 项通过。Common 另有 3 项、Order 另有 2 项依赖外部历史样本的检查跳过。离线 SQL 校验使用内存数据库，验证 20 种应阻止删除的状态。尚未在现役 MySQL 和业务数据上运行新逻辑，未完成真实 48 小时连续观察。此结果不代表业务容量、性能或现役上线验收。

### 回收中断的恢复

Common `a1f2d5b` 补齐后台重试。原始主文件的目录项已持久删除，但旧分段尚未删完时，即使提交索引已经压缩，后台仍会重新发现该分区。每次重试先验证原双副本的归档与恢复证明，按原始偏移将残留文件逐字节对照归档，同时验证整个解压流的已签名摘要。确认当前角色仍有效、原文件没有重新出现、候选文件身份未变化后才回收。遇到损坏、链接、越界、证据缺失或角色变化，保留现场并报告 `COMMON_RETIRED_WAL_DEFERRED`。

独立测试使用 80 次双副本提交和不同分段边界。A 有 40 段，B 有 80 段。在恢复测试目录重现索引已压缩、仅余两个不连续旧段的中断现场。验收要求历史并发读取通过、后台自动续清、两侧压缩历史与原件一致、冷启动后重新取得双副本确认。发布核验脚本要求上述续清证据出现在历史读取与冷启动之间。

压缩历史仍用于历史游标回读。快照保留期不授权删除 WAL 压缩历史。不能按文件日期、分段数量或磁盘使用率直接删除当前日志、提交索引或归档。现役部署是否已更新应以实际 JAR 摘要和现场回收记录为准。

## 2026 年 12 月 13 日：恢复一个对外模拟租户

当前命名空间为 `mac-demo-20261212-220047`。主站与交易页已恢复 HTTP 200，对外仅展示租户 `N26C9R`／`BTCUSDT`，保留 12 个注册用户名额；该租户的有资金做市／点价 Robot 正在运行，40 笔报价。其余四个验收租户已隐藏，Robot 通过原配置正常停止并撤去报价。旧模拟盘账户和历史按用户要求清空，没有创建业务备份；新盘上的验收数据仍作为本轮核验依据。

本轮完整 Common 资格为 `bounded-cold-common-candidate`／`bounded-cold-common-physical`：25 项 Native 和完整 Home 物理演练通过；同字节前置安全、分区隔离、冷恢复、大历史和 LOCAL 证据按既有规则逐项核验。四个业务进程和归档 worker 实读 JAR 均为 `3ef4f7f2…`，每侧 256 个认证角色、128 个写分区、零恢复占用，WAL 轮转为 256 MiB。最终观察窗口内进程未变化，Docker 自动重启计数为零；此前失败安装诊断中发生过受控停止、启动，不能描述为整晚从未重启。

公网 Chrome 已实际完成四笔 `0.01` 市价开多／平多／开空／平空，实时持仓及成交历史自动更新；成交手续费、盈亏和最终余额核对通过。重复出金只发生一次，客户余额从 `97.66141772` 减为 `96.66141772`。首次浏览器后审计观察到一条余额先于认证投影的差异，原 NO-GO 保留；Trade 代码在 Common 提交后直接更新出金 SQL，独立投影随后追上。已核验该笔 `P223:2:847` 的认证源事件、唯一出金流水及越过该坐标的财务游标，完整核账复查通过。浏览器测试增加等待这笔确切出金的认证投影，不以余额变化单独判定结束，没有修改业务资金或 Common 判据。

完整核账覆盖 15 余额、15 持仓及 299,037 条前驱链接，差异为零；单租户最近三分钟检查有 46 个唯一点价成交，44 组财务事件／126 条过账配对零异常。主站目录实查仅一个租户、一个品种、正在报价且允许注册，24 小时统计已有真实成交。公网 K 线已有新盘历史柱及实时订阅更新，页面无脚本错误；新盘没有清空前的历史柱。

新命名空间的自动归档定时器已启用，每十分钟运行。首轮 Order／Trade 各核验 256 个严格 READY 分区，处理 511 份旧镜像、原始约 4.28 GB，节省 3,555,610,624 字节（约 3.31 GiB）；未满 48 小时，过期删除仍为零。MySQL 实读 binlog 保留 21,600 秒、单文件 134,217,728 字节；容器标准输出和应用文件日志均有大小／份数轮转，虚拟机 journald 有容量限制。Mac 当前约 181 GiB、Colima 约 134 GiB 可用。该轮归档成功不能替代满保留期删除、所有初始／LOCAL WAL 及恢复引用总容量有界的长期证明。

本次修正的部署缺口包括：只从多个挂载中核验唯一只读控制目录；空环境仅挂载新 RSA、避免重复旧签名目录；发布清单锁定已审阅的交易页 `2b4f0db`／镜像 `31ef6567…` 及其双语手册；在 Linux 保留全部 30 个固定监听端口，避免被临时出站端口分配占用；保留原 APSSvr 的代理 JVM 参数；迁移同时补齐实体游标和审计游标覆盖索引。原 APSSvr 参数丢失曾导致行情连接超时，恢复相同参数后已实际连上公开行情。两个索引在线创建及重复执行均通过，不改业务记录。原失败安装／核账日志保持原结果，当前是在同一新盘完成后续验证，不是把一次失败的全流程安装改写为成功。

**范围仅为当前单租户模拟体验恢复。** 不代表全功能正式发布、一键空机安装全程无人工修正、长期稳定或性能目标已通过。完整 P0 实测接管约 55–57 秒、回主约 166–186 秒；冷恢复用例等待健康分区 ACK 为 42,991 毫秒，原 35 秒窗口未满足。持续 1,000 笔／秒、端到端 P99 ≤20 毫秒仍未验收，不得称生产性能达标。没有部署未合格的 Common 性能候选或用户尚未提交的原生改单工作。

证据位于 `/Users/kong/.opentradingcore/t554-inspection-20261210/`：`public-customer-001/funded-maker-acceptance.json`、`public-ten-charts/result.json`、`withdrawal-certified-projection-proof.json`、`exact-withdrawal-projection-postcondition.json`、`financial-after-browser-recheck.json`、`business-after-browser.json`、`actual-roles-final-one/result.json`、`public-one-tenant-directory.json` 及 `new-simulation-archive.log`。凭据、客户会话、数据卷及私有运行日志不得提交 Git。

## 2026 年 12 月 12 日：按用户要求清空旧模拟盘，全新恢复中

12 月 10 日巡检发现主站／交易均为 502、Colima 停止，Mac 仅剩约 6.1 GiB；12 月 8 日停机前的宿主日志已有 `no space left on device`。旧归档只能证明部分镜像压缩成功，未证明所有 WAL、恢复引用、数据库和日志总容量有界，不能将 12 月 5 日的当时运行通过沿用为本次健康结论。

用户本次明确要求“磁盘数据清理掉，重新恢复，不要备份”。已删除旧恢复盘克隆和两份旧模拟盘 SQL 归档，清除旧业务容器、时间戳命名的模拟盘卷，以及 120 个旧部署宿主业务数据目录；保留镜像、源码和启动配置用于原环境重装，没有建立新的业务数据备份，也没有触碰其他项目。日志清理约 13 GiB；数据清理与虚拟盘 discard 后，Mac 可用约 206 GiB、原虚拟机根盘可用约 145 GiB。旧账户、持仓、订单、成交与资金历史不再作为新盘恢复来源。

启动阻塞期间重置了原虚拟机的 EFI 变量。宿主 e2fsck 的偏移／设备方式未能完成修复，未以失败输出充作成功；随后通过原 Linux 开机检查，在显式 `fsck.mode=force fsck.repair=yes` 下完成五阶段检查，12 月 12 日 16:19:35 的 `systemd-fsck-root.service` 为 `Result=success`、退出码零。临时强制启动参数已撤回；仍是同一个 Colima，16 GiB／8 CPU／180 GiB，没有建立平行业务环境。虚拟机 journald 已设置 512 MiB 持久容量及 128 MiB 运行时容量。

清理范围的一项操作错误也保留记录：批量清理文本日志时清空了旧 Common 验收的 `return-a.log`，其原哈希无法再核验。新安装门禁因此正确拒绝旧证明；没有篡改封印、豁免哈希或放宽 ACK／Fencing。当前从固定测试修订 `0f0a6f7` 重新构建的 JAR 与此前生产 `3ef4f7f29ff91b1baf4173c185636d774582ee21f48362a089b0b75ba5e940d8` 逐字节相同，正在新目录重跑完整安全、冷恢复和双向物理故障门禁；完整资格尚未通过，业务安装仍等待。

后续原空环境安装继续使用既有部署、签名和恢复入口：重新生成命名空间／原生 RSA／Epoch，启用经验证的 256 MiB WAL 轮转，显式设置 MySQL binlog 六小时保留／128 MiB 轮转，安装新命名空间的自动归档，再注册十个有模拟资金的做市／点价租户，核验真实角色、成交、余额持仓、投影与公网浏览器。新的 Common 签名复用和 Trade 锁范围特性尚未部署。不能把清空磁盘、容器启动或当前门禁执行中称为十租户恢复成功。

首次完整复验最终为 NO-GO：368 项安全检查、四项冷恢复、四项在线 LOCAL 恢复及完整 Home 故障路径通过，但 Native 25 项中，冷启动不完整安装隔离用例缺少健康分区 ACK。现场显示健康 P002 已升到 Epoch 4、等待安装，子进程却从启动即计算五秒写入等待。测试修订 `b6c18f4`／`cc8767f` 将这五秒改为从真实物理写入者安装完成后计算，保留原父进程 35 秒期限；显式等待对端接管，防止快速返回只测到原 Epoch。未修改生产代码、JAR、租约、签名或 ACK／Fencing 判据。

针对性第四次运行已核验 P002 Epoch 4、提交水位 1、真实双副本 ACK、两侧物理 WAL 完全一致；故意不完整安装的 P000 仍保持隔离。此前失败原件保留。新冻结候选 JAR 仍为完全相同的 `3ef4f7f2…`，按既有资格脚本复用逐项校验过哈希的同字节前置结果，重新执行修订回归与全部 Native／Home 物理故障门禁；单项通过不等于新完整资格通过。

第二轮完整复验仍为 NO-GO：Home 通过，Native 25 项中相同用例再次超时。健康分区两侧 Epoch 3 重放凭据均已落盘，但尚未恢复可写；整份清单有一百多个分区同时进入恢复。门禁没有转为通过，也未部署业务。随后仅在诊断副本中延长观察：一轮在 35.656 秒完成，另一轮额外延迟返回节点五秒、扩大并发恢复范围后，在 95.616 秒完成；两轮均取得真实健康分区双副本 ACK、独立 WAL 一致性与故障分区继续隔离证据。这只证明这些运行最终收敛，不证明原 20／35 秒窗口或切换性能通过。

测试修订 `eac0745` 明确分离冷启动恢复正确性与延迟：该整节点返回场景的 READY／ACK 等待上限分别改为 120／180 秒，实际等待时长及原 20／35 秒窗口是否满足单独保存；原五秒 grant-refresh 等待、20 秒租约消失检查和所有物理签名、故障分区隔离、真正 ACK、WAL 相等断言保留。生产 JAR 完全未变，生产 15 秒租约未改。新完整物理门禁正在重跑；不得将延长测试等待称为性能修复或原延迟窗口达标。

按最新要求，恢复范围改为先上线一个对外模拟租户；基础业务验收创建的其他临时 Robot 将通过原配置关闭、等待正常撤去报价，不继续启动十租户报价。仍须完成新部署、真实角色核验、公网 0.01 双向开平与资金流水、实时 K 线和归档初始化后，才能报告该租户恢复。

本轮原始记录：`/Users/kong/.opentradingcore/t554-inspection-20261210/`；首次及第二次失败分别在 `requalified-common-candidate/qualification/state.json`、`cold-fixed-common-candidate/qualification/state.json`，当前资格进度在 `bounded-cold-common-candidate/qualification/state.json`，安装流程状态在 `fresh-reset-pipeline.json`。该目录中的命令配置和凭据不得提交 Git。以下内容为此前阶段记录。

## 当前版本：四节点轮转已开启，十租户恢复；完整故障连续性与历史容量仍未过

### 本轮收尾：按用户要求结束开发维护，保留系统自动运行

12 月 5 日 21:01 最终只读核对通过：Order／Trade 四侧实际均为 256 个角色、128 个主分区、零恢复占用，原进程身份未变，重启数为零。最近三分钟十 Robot／400 报价，42 个唯一点价成交，十租户均有资金过账，手续费／盈亏配对差异零，投影年龄两秒。20:59 完整核账覆盖 30 个余额、28 个持仓、12 个游标和 1,510,719 个前驱链接，差异均为零。该结论是当前运行正常；不覆盖此前中断，也不是长期稳定性或性能验收。[最终角色](/Users/kong/.opentradingcore/t554-retention-20261204/final-status-before-stop/result.json) · [最终十租户业务](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/business-final-before-stop.json) · [全量财务核对](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/financial-2059.json)

21:01:14 系统自带归档服务成功退出，本轮 Order／Trade 各 256 个严格 READY 分区，处理 36 份旧镜像，节省 437,452,800 字节，未满保留期的历史没有删除。Mac 可用约 90 GiB，最近 Colima 数据盘可用约 103 GiB。十租户 Robot 继续运行，报价临时 5000 ms、点价 1000 ms 不变；没有为本次收尾暂停、替换或重启业务进程，没有新增 Codex 定时巡检。

未上线候选如实封存：Common `e936f8c`／JAR `9a304ff0…` 的完整资格首次失败于保留主节点 P128 未在原 30 秒内进入恢复阶段；当时 512 份累计提交文件最大仅 2,163 字节，没有文件达到新复用快路径的 256 KiB 门槛。这不足以排除间接调度影响，也不能据此宣称失败与改动无关。同一冻结测试的串行对照中，已合格 `4edf…` 用时 237.021 秒通过，新 `9a30…` 用时 224.653 秒也通过；原失败保留为 NO-GO，根因尚未确定。测试提交 `1006dac` 只补超时阶段诊断，原 30 秒期限和判据未变，生产 JAR 逐字节仍为 `9a30…`。该新诊断版本已构建、提交到特性分支；按用户本次结束要求，**未启动新的完整重跑，也未替换现役 Common**。[同条件对照](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/common-cache-cold-diagnostic/comparison.json)

Trade 特性提交 `599753e` 使用已完整通过 P0 的 Common `4edf…` 接口，在业务锁内完成捕获、精确 HEAD 校验和临时文件 fsync，再在锁外执行原不可变封存与 pin 发布。真实 TCP、独立物理 WAL、原 RSA 的并发检查通过，旧锁范围对同一检查如预期失败；现役同等 1536 MiB／G1 堆下，包含大镜像、完整字段、风险派生和新并发检查的 14 项全部通过。人为缩到 512 MiB 的大镜像检查内存不足仍保留，不声称支持该堆大小。验证采用源代码 `18acf49` 已有的捕获／codec／入站／恢复四个外层类完整组合，不把新捕获类单独塞进旧 codec 依赖。此 Trade 特性已推送，**尚未部署或修改根仓业务版本固定值**，用户原生改单未提交工作未合入。[Trade 接入正反验证](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/trade-prepared-snapshot/proof.json)

根仓补齐后续排障证据：归档查询失败仍不允许处理分区，但会记录 manifest／leases／poison 阶段和异常类别，不输出控制载荷或会话；归档与安装器 19 项检查通过。CI 失败记录保留有限归档 journal 和浏览器 RPC 数值结果，不导出用户、订单、密码、会话或截图；实际 YAML 和嵌入 Python 已验证数字字符串 429 保留、敏感字段排除。这些排障改动不等于两种 Linux 空机失败已修复，本轮不再触发新构建或发布。

继续保留四项未完成：严格／异步持续 1,000 笔/秒且端到端 P99≤20 ms；完整十租户故障连续性与偶发恢复超时根因；初始／LOCAL WAL、恢复引用历史和 SQL 历史的长期容量；AMD64／ARM64 空机浏览器全链路和正式一键安装器发布。现役可继续观察运行，不能据此宣布整体生产验收完成。

### 12 月 5 日 20:45：当前业务恢复、完整 Common 快照门禁通过；整体仍 NO-GO

19:34 只更新交易 Web，修复品种缺少数量精度时把小数盘口数量取整为零的问题。缺失、空值和非法精度使用八位后备精度，明确的零位精度仍保留。源码 `2b4f0db` 已推送，现役镜像 `31ef6567…`；五项 Mocha 检查通过，旧实现对同一检查有一项如预期失败。实际候选的 PC／手机、匿名／登录四种界面重新截图，中文 13 页和英文 9 页手册同步更新并逐页渲染检查。公网实际 Chrome 已确认修复后的盘口小数，以及两份规范 PDF 地址的 HTTP 200、application/pdf 和与发布文件相同的 SHA-256。仅更换 Web；四个业务投票者身份与启动时间未变。[部署及公网证明](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/web-deployment.json) · [双语 PDF 字节核验](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/public-dual-pdf-proof.json)

仍发生过自然负载下的业务中断：19:42 只有六个 Robot／240 笔报价，19:48 两侧 Order 实读仅各 251 个已认证角色，Trade 为 256／128。没有第三次暂停 Robot，没有修改恢复文件或重启投票者。20:27 原 Common 自主恢复后，四侧实读均为 256 角色、128 主分区、零恢复占用、零重启。20:33 最近三分钟十 Robot／400 报价、43 个唯一点价成交、十租户资金过账配对无差异，投影年龄零秒。报价仍为临时 5000 ms、点价 1000 ms；此次当前业务通过不能抹去此前中断，不能称长期稳定或原负载性能通过。[四侧真实角色](/Users/kong/.opentradingcore/t554-retention-20261204/unattended-return-2027/result.json) · [十租户当前业务](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/business-2033.json)

Common 快照候选 `dc117f3`／`4edfa889…` 于 20:19 完成完整 P0：373 项安全、两项分区隔离、四项冷恢复、四项在线 LOCAL、受限堆大历史、25 项 Native 物理故障，以及双向独立 SIGKILL、第二次恢复中断、256 分区自动追平回主和两侧 WAL／快照一致。退役原 WAL 实际回收和压缩归档后冷重放也通过。完整资格只属于该精确 JAR，不等于 Order／Trade 业务接入或交易性能通过；该版本尚未替换现役 Common。[完整资格及封印](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/common-snapshot-lock-candidate/qualification/state.json)

新的 30 秒现役 JFR 发现 Order 历史归档核验在 `compactRetiredLocalWal → requireIndependentCommittedCheckpoint → openExistingCumulativeReadOnly` 路径反复执行 RSA。已有缓存只覆盖同一路径的已扫描文件，写入者关闭时未保存已验证结果，独立字节相同副本也需重扫。Common `e936f8c` 扩展原有内存缓存：写入证书已验证并实际 force，关闭时完整读回 SHA 与累计预期字节相等才保存；其他物理文件仍独立全量读取，全部字节、长度和成员摘要一致才复用。改变任一字节、身份或尾部仍走原完整验证和拒绝路径；不缓存 ACK、角色、租约、退役或恢复授权，不引入新的持久化证明。48 项针对性检查零失败、零跳过；同一新测试配旧 JAR 有三项成本断言如预期失败，400 条记录重复 RSA 从 800 次降为零次。这是成本与信任边界证明，尚不是现场吞吐、切换延迟改善或超时根因已完全确定。冻结新 JAR `9a304ff06c933b4cc6cd0ecf656516049477800240a09fbf776983923a1fd7e6` 已在独立目录重新开始完整 P0，不复用旧字节的资格。[原采样](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/runtime-pressure-order-recovery-summary.json) · [旧实现负向对照](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/common-writer-proof-reuse-old-negative.json) · [新完整资格进度](/Users/kong/.opentradingcore/t554-projection-atomic-20261205/common-writer-proof-reuse-candidate/qualification/state.json)

自动镜像归档 20:20／20:30 两轮均成功，后一次核对 Order／Trade 各 256 个严格 READY 分区，处理 26 份旧镜像，实际节省 244,690,944 字节，过期删除数仍为零（本轮数据未满 48 小时）。20:36 Mac Data 约 92 GiB 可用，Colima 数据盘约 103 GiB 可用。归档成功不代表初始／LOCAL WAL、被恢复链引用的旧历史及 SQL 总量已受控；未经决定的业务历史删除仍未开启。

GitHub `47509972772` 的全部 13 个组件双架构构建和两种控制隔离检查均成功，但两种空机端到端仍失败：ARM64 安装、归档初始化和首租户四笔开平成功，第二租户首笔市价单拒绝或超时；AMD64 较早的初次归档检查成功，后续安装复核得到两套 READY 均为零而停止。加密现场诊断已下载并在本机解密，两套均记录十 Robot／400 报价及十租户曾有点价成交；不足以证明拒单瞬间和 READY 采样失败的唯一原因。不得把构建成功当安装验收通过，本次正式安装器打包已跳过。下一候选须保留实际 RPC 拒绝码和归档查询失败阶段，再验证修复，不能调宽交易、ACK 或隔离条件掩盖失败。

### 12 月 5 日 18:27：投影原子更新已部署，十租户恢复，Common 性能候选独立验证

本轮先核对未提交变更和现役状态，未合入 Order／Trade 用户尚未提交的原生改单工作。现役两套见证及 Order／Trade A/B 均继续使用合格 Common `3ef4f7f2…`，四业务节点开启 256 MiB WAL 轮转。没有重启或替换这四个投票者，没有修改租约、ACK、RSA 或隔离规则。

Projection `29674a0` 把源事件、余额／持仓物化及财务游标移到同一 MySQL 事务；保留原始事件身份、连续前驱、幂等、字段和缺口校验，以及原修复线程。真实独立 MySQL fixture 的 60 项检查全部通过；移除原子挂钩的负向对照有 7／8 项如预期失败。现役精确运行依赖的针对性检查为 19 项通过；尝试将整个源码测试集套到旧运行镜像时，5 项因该镜像未包含不相关的新查询／会话类失败，原始失败保留，不能报告整套旧运行时全通过。fixture 数据库、临时账号、连接文件和隧道已清理，没有向 Git 提交凭据。

仅更换 Projection，镜像为 `4fef62ce…`，与原镜像相比仅两个 outer class 改变，103 个其他应用／依赖文件未变，部署 Compose 已固定该镜像。20 次连续取样均未见源水位与财务游标差异。维护后业务门禁仍曾失败：Trade P055／P161／P188 已在部署前或部署期间退出业务 census，部分租户无法成交。首次完整在线核账又超过原 120 秒期限，按 NO-GO 保留；不能把游标原子性修复称为 Common 故障已解决。

17:48 按已授权风险维护正常暂停 Robot，未重启 Common 节点。原 Common 自动完成恢复，实读四侧均回到 256 角色／128 主分区、零恢复占用、零重启后，全量核对 27 余额、27 持仓、12 游标及 1,278,359 个前驱链接零差异；这次是在暂停报价时核验。18:00 恢复原 Robot 容器。18:22 四侧真实角色再次通过；最近三分钟十 Robot、400 报价、316 笔唯一成交，279 组资金事件／796 条过账配对零异常，投影年龄 3 秒。该结果不替代十租户 SIGKILL 连续性或持续性能验收。

30 秒 JFR 只采现有十租户流量，不计为性能压测。Trade A 在 `TradeStateCoordinator.withCertifiedPartitionIdLock` 的相关锁等待最大约 6.922 秒，快照封存路径有大量文件写入；复制等待也有秒级样本，并且存在签名验证及历史重放开销，不能据此将根因归于 Docker 磁盘。现有调用在业务分区锁内完成大快照捕获、封存和发布；Common `dc117f3` 保留捕获时同一 writer monitor、前后真实提交 HEAD、fsync、原不可变 seal 和单调 pin，仅新增 Common 自己创建且不可由业务伪造的已准备快照句柄，允许业务在捕获后释放域锁、再完成原发布流程。旧的一次调用接口保留。15 项针对性测试全部通过，涵盖继续真实双副本提交后再发布、放弃清理、损坏拒绝、嵌套写入隔离和旧 pin 防回退。冻结 JAR `4edfa889dad0203eecb3e6f3d03ee219d712388de3d59477dbd2ddd0e9fbd747` 正在独立串行完整 P0，未部署或接入业务；不能报告现场持锁耗时已降低。

18:30，现役以 `ALGORITHM=INPLACE, LOCK=NONE`、一个 DDL 线程创建实体／日志坐标覆盖索引，耗时 209.074 秒，没有修改业务记录或替换投票者。源码 `4006432` 将该索引纳入新建表和幂等迁移，52 项普通回归通过，8 项显式凭据集成检查本次跳过。完整只读核账使用同一覆盖索引，原字段／前驱／游标／额外实体检查、同一事务快照和 120 秒总期限均保留，并增加单条 SELECT 的服务端 110 秒上限。十 Robot 持续运行中，全量核验在 17.564 秒通过：27 余额、27 持仓、12 游标、1,356,467 个前驱链接零差异。此前无该索引的在线核账超过 120 秒，失败原件保留。该耗时仅为核账，不是交易 P99。Projection 运行镜像仍为 `29674a0` 的两 class 原子更新版本；额外索引已在线生效，新增迁移源码尚未替换该进程。

18:38／18:43，公网浏览器在 UICUAK 新客户 100 模拟资金下，两次 0.01 市价开多均被拒绝；第二次取到明确 `429 ORDER_BUSY_RETRYABLE`、882 ms 回包，未生成订单。只读检查当时两侧去重约 54.5／65.6 万条，均低于现役 100 万上限；后续检查 UICUAK 无持续待结算堆积，四侧 census 已恢复 256／128。这些后续采样不足以确定拒单瞬间是哪一条准入门禁，不能据此归因于容量满或称持续业务全部通过。浏览器新增保存每次市价请求的明确回包、请求号及时间，未重试或放宽验收。原 UICUAK 的测试账户达到了原租户用户配额，后续一次注册被正确拒绝，此次仅记录为测试前提不满足，未扩大租户权限。

18:47，按已授权演示资源保护范围，临时将十个现役 Robot 的 `refresh_interval_ms` 从 1000 改为 5000，原值和十行变更留证；点价间隔保持 1000 ms，十租户、原账户和 400 个报价维持，不重启或绕过任何 Common 安全检查。这是降低模拟报单压力以复验客户可用性，不代表同等负载性能改善，也不能消除此前两次拒单失败。新 Common 尚未部署。

18:50，再次实际发现 Order P000／P009／P057 退出认证 census，对应三个 Robot ERROR、零报价，其余七个仍工作；同轮 Trade 四侧角色正常。这次恢复对象实读 `trigger=POISONED_PRIMARY`，不能归因于 WAL_ROTATION。日志包含一次复制控制请求超时，之后旧主 Epoch 被保护性隔离；尚未确定该超时是否由快照、调度、I/O 或 GC 引发。18:54:23 正常暂停原 Robot 降压；两侧进程未变，未修改任何签名或恢复文件。18:59 四侧全部回到 256／128，随后核对 29 余额、27 持仓、12 游标及 1,401,375 个前驱链接零差异，才恢复原 Robot，继续使用临时报价 5000 ms／点价 1000 ms。暂停与恢复均留证，不能把本时段写为不间断稳定运行。

JVM 停顿诊断未完成：原 G1 日志包含并发打印交错，严格解析器遇到无法认证的记录即返回 `NO_GO_INCOMPLETE_PAUSE_OBSERVATION`，首次原件保留。没有因此声称 GC 停顿为零，也没有调宽 3 秒复制超时或 15 秒租约。最近十分钟内核未见新 I/O／文件系统／OOM 错误；该有限窗口不代表长期无故障。

19:05，受保护配置下公网 GZTZOA 新客户完成四笔 0.01 市价开多／平多／开空／平空，四笔成交历史自动更新、开仓实时持仓数量与平仓消失检查均通过；此轮显式开启 `SIMULATION_TEST_POSITIONS=true`／`SIMULATION_TEST_WITHDRAWAL=true`，未开启额外订单类型检查。双方成交和手续费／盈亏 SQL 配对通过，最终平仓余额 96.05769736；同一出金请求提交两次后余额只减少 1，为 95.05769736。四笔浏览器 RPC 回包分别为 741／997／1451／1782 ms，仍明显偏慢；这是浏览器交互回包样本，不是原生 TCP 压测或 P99。原其他租户和持仓未被代为平仓。该通过是在报价 5 秒的临时配置下，不能覆盖报价 1 秒时两次 429 失败，不能宣称同负载性能或长期稳定已通过。恢复后只读业务检查十 Robot／400 报价，三分钟窗口 39 个唯一成交、十租户均有过账、配对异常零；窗口部分覆盖启动等待，不能将此计数当持续容量。

19:06，浏览器结算后的完整核账通过：30 余额、28 持仓、12 游标及 1,406,050 个前驱链接零差异。Common `4edf…` 的全部前置资格均已完成，含两项分区独立恢复、373 项安全检查、受限堆大历史、历史前缀、四项冷启动和四项在线 LOCAL 恢复；完整真实进程故障阶段已于 19:04 启动，尚无最终封印，仍禁止业务集成。

18:20 自动快照归档读取 order／trade 各 256 个严格 READY 分区，成功处理 38 份旧镜像，压缩节省 831,713,280 字节，未到 48 小时保留期，过期删除数为零。MySQL binlog 6 小时过期已观察到实际删除。Mac 当前可用约 69 GiB；仍有持续新增的 SQL 事件／变更、初始／LOCAL WAL、累计提交索引和被恢复链引用的压缩历史，故总容量未被证明有界。业务历史期限仍待负责人选择，未启用未经同意的历史交易删除。

证据：`/Users/kong/.opentradingcore/t554-projection-atomic-20261205/`，包含原子事务正反测试、精确镜像差异、部署记录、暂停／恢复记录、现场业务与财务核验、JFR 和新的独立 Common 资格；四侧角色原件在 `t554-retention-20261204/post-common-refactor-1822/`。整体长期稳定、全历史回收、严格／异步持续 1,000 笔/秒且端到端 P99≤20 ms 以及完整对外候选发布仍为 **NO-GO**。

### 12 月 5 日：主站 500、文件系统离线修复与重新部署（进行中）

09:51 公网主站返回 nginx 500；Mac 仅余约 376 MiB，Docker 健康检查和虚拟机执行命令同时出现 I/O error。此前归档成功不能作为长期磁盘安全证明。MySQL 数据目录约 57 GiB，其中 29 份 binlog 合计 29,799,193,177 字节，实际启动配置保留 30 天。

用户已明确授权重新部署恢复。先清理确认停用的旧模拟盘数据及轮转应用文本日志；保留当前账户/WAL和最小证据。在数据库核对无复制消费者后，使用 MySQL 自身的 `SET PERSIST` 和 `PURGE BINARY LOGS BEFORE` 将原模拟盘 binlog 改为 6 小时、轮转目标 128 MiB，未手工删除数据库文件。Mac 可用空间恢复到约 32 GiB。单文件轮转和按时间过期均不构成总容量硬上限，单个大事务也可能超过轮转目标。

原 Colima 停机后保留本地 APFS 克隆。只读核验显示孤立文件记录和分配表不一致；内核完成 journal 恢复后，再离线核对无目录引用的记录并修复。最终完整 `e2fsck -fn` 五阶段通过、退出码 0；重新启动后 `systemd-fsck-root.service` 的 Result=success。原盘克隆只用于本轮回退，不能永久占住被回收的数据块。

新模拟盘 `mac-demo-20261205-104500` 正在原 Colima 重新部署，使用已完整验收的 Common `3ef4f7f2…`、真实双侧出生签名与 256 MiB WAL 轮转，保留 ACK/Fencing 和 15 秒租约。新模拟盘 binlog 固定为 6 小时/128 MiB；通用 Compose 默认改为 24 小时/128 MiB，并在 `.env.example` 明确复制/PITR需独立确定保留窗口。Mac 新安装最低余量提高到宿主 32 GiB、Docker 文件系统 8 GiB；这只是启动门槛，不是运行期容量保护。

新盘已通过 Order-only/Trade 下单、撤单、撮合、SDK 资金持仓/流水和公开成交比对，基础业务验收约 104 秒。十个新模拟租户完成自动审批、注资和 Robot 报价；两条业务测试生成的 QA 租户只停用了它们自己的 Robot，避免挤占持续十租户流量。四节点各 256 分区、128 写分区、256 MiB 轮转、归档线程及 Common JAR SHA 实查通过，进程无重启；全量核对 26 余额、26 持仓、12 水位和 3,234 个前驱链接，无差异。公网主站和交易页均为 HTTP 200。

归档安装补齐真实就绪验证：原来 systemd 返回 success 时，即使地址错误导致跳过全部分区，也会报告安装通过。本轮保留首次错端口记录并纠正为新盘实际端口 49181；安装器现在另外用已安装归档代码读取该地址和命名空间，任一服务没有可核验的 READY 分区就明确失败，正确配置实查 order/trade 各 256。原归档保留/安装/轮转门禁共 23 个测试通过，包含退出成功但零可用分区的反例。

旧盘回收期间 I/O 等待明显升高，个别 Robot 曾 ERROR 后自动恢复，不能将该段写成平稳运行。已在维护范围内暂停新 Robot，降低 Docker 后台 I/O 优先级，先完成旧模拟盘回收，再恢复十租户并复核。此处尚不宣告长时间稳定：初始/LOCAL WAL 和归档历史完整容量边界、业务历史保留、Trade 去重过期/引用回收，以及持续吞吐、P99 和故障连续性仍 NO-GO。不能把清理或重新部署写成长期稳定验收通过。

回收后：已移除原盘停用容器、九个旧数据卷及原宿主 data/log；临时克隆的目录项已删除，APFS 仍在后台完成空间回收。对原文件系统完成 fstrim，工具报告 130.6 GiB trim；Docker 文件系统可用约 143 GiB。恢复 Docker 原 I/O 优先级，并于 11:00:59 恢复新 Robot 后，I/O pressure avg10 降到约 0；Mac 可用空间达到 108.8 GiB，仍在归还空间。

恢复后十 Robot / 400 报价通过，最近三分钟 235 笔唯一成交、分录配对零异常。Playwright 用公网新客户以 0.01 完成开多、平多、开空、平空四笔结算；无测试错误，客户最终余额 97.21169795。随后全量核账 27 余额、27 持仓、12 水位、24,858 个前驱链接无差异；四节点真实角色及 Common SHA/轮转/归档线程再次通过，未新增故障注入。最初浏览器尝试遇到 Robot 清理期间的不可用状态，原证据保留；恢复等待脚本另有 shell 引号错误，已标为无效探针，不计为实际 Robot 恢复失败，实际 SQL 和业务检查重新取证。

本轮代码 `4155d5c` 已推送发布分支；仅维护配置、归档安装成功判据及对应测试/文档，不含用户尚未提交的业务改动。业务历史保留 7 天后安全清理，或全量保留并配置外部存储，仍待负责人选择；未授权自动删除当前业务历史。系统恢复运行通过与长期容量/性能验收保持分别记录。

此前候选构建 `ef18820` 的组件双架构构建和 ARM64 新机十租户页面验收已通过；x86_64 页面验收在四笔开平仓已结算后报 `Resting limit order rejected`，整套发布仍失败，没有正式发布安装包。该问题与本轮本机文件系统故障分开记录。

证据目录：`/Users/kong/.opentradingcore/t554-recovery-20261205/`；包含原容器私密清单、MySQL 配置/清理结果、修复前后 fsck 和重新部署日志。私密证据和数据盘不得提交 Git。


### 12 月 5 日 01:40：十租户已恢复，维护后核账通过，长期门禁仍 NO-GO

Trade A/B 已逐台部署同一业务索引镜像 `11a27117…`，原 Common `3ef4f7f2…`、Shared 和其余业务字节保持不变。两轮均完成 256 分区严格 Home 及两侧物理 WAL／镜像比对。A 的接管／回主阶段为 143.352／606.160 秒；B 为 97.868／536.181 秒，TERM 停进程另有等待。两轮 Robot 均暂停，所以这些结果只证明原卷物理恢复，不替代十租户故障连续性或交易性能验收。

A 完成后先核对四节点真实角色及完整账本，通过后才更新 B。B 完成后同样通过四节点各 256 角色／128 写分区、零恢复占用，以及 22 余额、22 持仓、十水位、1,358,966 个前驱链接，才于 00:57:17 启动原 Robot 容器。容器 ID、镜像、账户和业务数据保留，报价暂停约 39 分钟。恢复后三分钟十 Robot RUNNING、400 报价、471 笔唯一成交、十租户均有成交与分录，配对零异常。耗时仍长，不宣告长期稳定或高性能达标。

恢复报单后的全量核账曾多次超过原 120 秒取证期限，原记录均按 NO-GO 保留。分阶段实测：事件范围扫描约 50 秒、前驱链约 36 秒；两者访问包含大 payload 的事件聚簇行，余额／持仓核对尚未结束就超时。在线以 INPLACE／LOCK=NONE、单线程增加 `idx_trade_projection_audit_cursor(partition_id,source_epoch,journal_seq,previous_epoch,previous_seq)`，约 69 秒完成，未停服务或修改账本记录。优化器仍会挑选旧聚簇索引，因此仅对全量核验的三处事件扫描显式指定覆盖索引；所有范围、前驱链、游标、余额、持仓条件和 120 秒时限保持。最终约 48.068 秒完成，全量核对 22 余额、22 持仓、十水位及 1,471,804 个前驱链接，无差异。这是核账扫描性能，不是交易 TPS／P99。

Projection `9f5d16d` 已将覆盖索引及现役已有的时间／近期类型索引纳入新建表和幂等在线迁移，52 项原有回归通过。当前库索引已生效，现役 Projection 进程保持运行。Trade 业务索引 `6bd8032` 的新镜像只变更一个 class，13 项真实镜像回归与约 96 MiB 堆的 105 万成交回执＋105 万终态容量检查通过，未改变去重保留期。

Linux 重启用例不再假定“整台 A 重启后 P001 必须永远保持 Epoch 2”：重启前仍检查单分区故障未动 P001；重启后必须读回原提交前缀、取得真实严格双副本新 ACK、核对业务状态，再退出两个测试进程后独立核验磁盘证书和 WAL。首次补充测试错误地独占打开活动 WAL，原失败保留；修正核验顺序后在候选 `8d329933…` 及现役精确 JAR `3ef4f7f2…` 都通过。本机两次都走 P001 Epoch 2，原 Linux Epoch 4 的现场仍需 CI 验证，不将其称为已定位的数据损坏或重复成交。

发布 Common 引用使用测试回移 `0f0a6f7`：仅改 Native 测试，819 份生产 class 与现役合格 JAR 逐字节相同。高级开发分支 `3fee50b` 的检查点／直接 census 改造仍未完整通过全部门禁，未集成到现役或本次发布引用。候选构建仍须完整 CI 通过，未正式发布。

快照归档 timer 持续运行；严格历史已见实际 raw WAL 回收，但初始 E2／LOCAL 历史和压缩历史总量仍未完成安全回收接线。严格／异步持续 1,000 笔/秒、端到端 P99≤20 ms、完整十租户故障连续性与长期稳定性仍未验收。保留全部 NO-GO，不新增现役故障、不重启 Colima、不删现役 WAL。

证据：[A 维护](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-trade-a-term-6l51wx2_/evidence.json) · [B 维护](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-trade-b-term-4zqb9_6b/evidence.json) · [B 后角色](/Users/kong/.opentradingcore/t554-retention-20261204/trade-index-after-b-roles/result.json) · [三分钟业务](/Users/kong/.opentradingcore/t554-retention-20261204/trade-index-range-clear/business-after-robot-resume-three-minutes.json) · [全量核账与耗时](/Users/kong/.opentradingcore/t554-retention-20261204/projection-event-covering-index/financial-covering-timing.json) · [原查询超时阶段](/Users/kong/.opentradingcore/t554-retention-20261204/active-financial-query-stage-timing/result.json) · [在线索引](/Users/kong/.opentradingcore/t554-retention-20261204/projection-event-covering-index/state.json) · [测试回移及生产字节比对](/Users/kong/.opentradingcore/t554-retention-20261204/restarted-unaffected-3ef-backport/commit.json)。

### 12 月 5 日 00:02 新故障：Trade 恢复拖慢业务，当前重新 NO-GO

00:02 真实业务复核失败：十租户仅三个 Robot 保持活跃，120 报价，最近一分钟仅两个租户有实际成交；随后状态波动到五个活跃，不能继续引用 23:45 的十租户通过结果。四个业务容器没有退出、重启或新 OOM。进程内核对 Order 两侧仍为 256 角色／128 写分区；Trade A 为 250 角色／124 写分区，B 为 252／126，P009、P126 写入已隔离，P086、P100、P116、P189 正在恢复，原资金与 ACK 校验继续拒绝不安全写入。

Trade 两侧各有四个 Home 恢复在途。现场线程栈证明 A 正在为恢复再次扫描原严格 WAL，B 在既有业务恢复应用中逐条清理租户的 RocksDB 临时去重索引；单次维护 tick 持续数分钟。后续源码复核更正初始归因：`CommonCertifiedPartitionAssignments.all` 支持当前可用的部分分区，`find` 仅拒绝缺席的目标分区；不能据此认定 Common 拒绝整份清单。现场有全局定时任务因异常中断该次调用，但影响范围仍须沿具体业务循环核对。VM 7 GiB swap 全满、可用内存约 2.5 GiB，CPU 压力偏高；尚不将资源压力认定为唯一原因。

优先现役恢复，已经仅取消本机独立候选验收的四个自有进程，保留此前 371 项安全通过及后续阶段原记录。取消属于主动释放资源，不是完整资格通过，也不掩盖前一轮真实断言失败。没有重启现役业务、Colima 或删除原 WAL、修改签名／Epoch／租约／资金检查。新候选仍不部署，十租户完全恢复和核账前不追加现役故障演练。

证据：[业务原失败](/Users/kong/.opentradingcore/t554-retention-20261204/business-20261205-0002.json) · [原 JVM 角色](/Users/kong/.opentradingcore/t554-retention-20261204/incident-0004-roles/result.json) · [恢复线程字段](/Users/kong/.opentradingcore/t554-retention-20261204/incident-0006-worker/result.json) · [主动取消独立验收的范围](/Users/kong/.opentradingcore/t554-retention-20261204/qualification-cancelled-for-live-incident-001.json)。

### 00:25：原进程恢复完整角色；索引优化开始受控部署

00:18 按既有授权正常暂停同一 Robot 容器，原容器退出码 143、没有删除业务记录。00:23 四个原业务进程自行恢复 256 角色／128 写分区／零恢复占用，未重启节点。随后完整只读核账通过 22 余额、22 持仓、十水位、1,358,966 个前驱链接。该结果证明本次原卷恢复收敛，原长时中断仍为 NO-GO；Robot 暂停期间不能宣称十租户持续成交。

Trade `6bd8032` 只优化原有一次性去重索引：清理一个租户时用两个前缀范围的原子 WriteBatch，代替持有共享索引锁逐条扫描、逐条删除；每租户计数仍由原写入和恢复路径重建，不引入新的恢复或资金证明。新镜像 `11a271176db8fecfc1061f87fe8abadde99e2d7a1182b5f2279648ebac599aad` 对比原基线的 314 个业务／依赖文件，精确只变更一个 `TradeExecutionReceiptIndex.class`，原内部类、Common `3ef4f7f2…`、Shared、其他类和配置均不变。13 项原有及新增回归在实际镜像 JDK／依赖中通过；另用约 96 MiB 堆实际保留 105 万条成交回执与 105 万条终态记录并清理临时索引，通过跨租户隔离。这些均不是交易 TPS／P99 或 HA 通过结论。

沿用已合格 Common 开始逐台更新 Trade A，A 未恢复全部双副本前不更换 B；完整核账后再启动原 Robot。Common 直接 census 候选及检查点候选仍未集成，此次应用更新不更换 Common 或放宽物理 ACK／15 秒租约／隔离。

[暂停记录](/Users/kong/.opentradingcore/t554-retention-20261204/robot-controlled-pause-20261205-0020.json) · [原进程恢复角色](/Users/kong/.opentradingcore/t554-retention-20261204/incident-0025-roles/result.json) · [核账](/Users/kong/.opentradingcore/t554-retention-20261204/incident-0025-financial.json) · [精确镜像清单](/Users/kong/.opentradingcore/t554-retention-20261204/trade-index-range-clear/image/reviewed-classes.json) · [百万容量与隔离](/Users/kong/.opentradingcore/t554-retention-20261204/trade-index-range-clear/isolation-and-capacity/proof.json) · [A 本次维护进度](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-trade-a-term-6l51wx2_/evidence.json)。

### 12 月 4 日 23:55 实况：现役保持运行，新候选仍未获准上线

四个业务节点的真实 JVM 已统一合格 Common `3ef4f7f2…`，全部启用 256 MiB 轮转；每节点 256 角色、128 可写分区、零恢复占用，原进程无新增重启。Order A/B 的去重分区索引补丁已按精确 class 清单逐台部署，所有其他业务类、依赖和数据卷保留。B 维护的接管／回主阶段为 85.893／496.907 秒，512 对物理文件一致；完整十租户窗口仍有 NSZTCB 点价 104.9 秒、X44SDE 报价 102.8 秒间隔，保持 **NO-GO**。此前 A 的全窗口失败也保留，不能用当前正常或单租户通过覆盖。

恢复后完整核账通过 22 个余额、22 个持仓、十个水位及 1,101,412 个前驱链接；A 维护后的短暂 SQL 游标落后原失败保留，同一完整检查在自行追平后重新通过。23:45 左右只读一分钟复核：十 Robot RUNNING、400 报价、78 个唯一点价成交，十租户均有成交；本次只证明当前业务正常，非长期稳定或新一轮 HA 验收。[真实角色](/Users/kong/.opentradingcore/t554-retention-20261204/status-2351/result.json) · [Order B 全租户原失败](/Users/kong/.opentradingcore/t554-retention-20261204/order-index-b-all-tenants-continuity.json) · [完整财务核对](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index-qualified-image/financial-after-b.json)。

JFR 只读采样发现 LOCAL 写入的业务重放门禁反复生成和排序整份 256 分区 DTO。Common `80756ed` 增加直接读取现任认证 census 的工厂入口，每次仍核对现行分区／Epoch／主备及原重放结果，不缓存权限；现役业务尚未接入。冻结 JAR `e58d1400…` 首次完整安全阶段 370 项执行中有一项失败：拒绝证明后的尝试次数为 2，预期 1，原资格保留 NO-GO。测试提交 `001a275` 仅隔离该单测自己的独立续租定时器，并新增注入错误唤醒的反向检查；相同 27 项在旧／新 JAR 均通过，但原失败的完整因果尚未证明。生产 JAR 完全相同，新目录正在从头运行全部门禁；本轮安全阶段已执行 371 项、零失败，三项既有外部历史跳过，完整物理阶段尚未完成。[首次失败原件](/Users/kong/.opentradingcore/t554-retention-20261204/direct-census-candidate/qualification/state.json) · [同一测试旧／新比较](/Users/kong/.opentradingcore/t554-retention-20261204/proof-rejection-scheduling-diagnostic/deterministic-fixture-v2-results.json) · [完整重跑](/Users/kong/.opentradingcore/t554-retention-20261204/direct-census-fixture-v2-candidate/qualification/state.json)。微基准中的分配／CPU 减少不能换算为 TPS 或 P99，业务性能仍未验收。

Root `9a7473e` 的 GitHub 运行 `47352175308` 已失败于 Common Native：`restartedReplicaReplaysBeforeOpeningPublishedStrictReady` 断言未主动 poison 的 P001 应保留 Epoch 2，实际为 Epoch 4。失败时 P001 清单为 A 主、严格 READY；同时多个其他分区也升轮。这里的 2／4 是 **Epoch，不是重复成交次数**。测试确实重启整台 A；是否为合法额外接管并安全回主，仍缺该次独立物理字节的完整诊断，不能径直改断言或称为已修复。其余组件构建成功不覆盖核心失败；该候选不发布。[已解密的有界诊断](/Users/kong/.opentradingcore/t554-retention-20261204/github-9a-diagnostics/decrypted/common-diagnostics/processes/replica-restart-before-ready/final-manifest.txt)。

归档 timer 最近于 23:50:13 触发、23:50:24 成功退出。后续干净严格历史已有实际原 WAL 回收，但初始 E2／LOCAL 历史尚未打通，自动轮转和快照 gzip 不能等同于总容量有上限。批准的检查点方向已完成一个最小修复 `eabd965`：复用已有双签、双侧独立安装、重放完成与旧轮退役校验，让接管节点也能从其 LOCAL→STRICT 检查点读回历史基线。相同真实演练文件副本在旧版明确失败、新代码通过；过时版本、损坏退役签名、两侧共享同一文件、缺失早期历史均仍拒绝。冻结 JAR 为 `8d329933364d9664de2f95f947d06545e2e074135129da3440ea4276b2c7d4c7`，使用冻结源码编译的同一最终用例重跑仍为旧 JAR 失败、新 JAR 通过。另有 14 项保留／回收单元检查通过，一项既有外部历史用例跳过。此结果仅为检查点恢复入口和离线读取，不是完整冷启动、现役回收或 GC 接线通过；未删除任何现役 WAL。[红绿原始结果](/Users/kong/.opentradingcore/t554-retention-20261204/away-checkpoint-probe/frozen-formal-readback-results.json)。

按用户清理老数据的既有授权，仅删除已核实无容器挂载、进程打开或启动引用的旧 `20261129-005941/runtime/data/mysql`，实际释放约 25.26 GiB；当前模拟盘、VM 卷、身份、业务记录和所有合格 Common 物理证据保留。23:51 Mac Data 可用约 36 GiB。未停 Colima、未离线修盘，历史文件系统错误仍按用户决定延期。[清理范围及前后容量](/Users/kong/.opentradingcore/t554-retention-20261204/old-demo-1129-mysql-cleanup.json)。

当前阻塞仍是完整十租户切换连续性、两项恢复候选／Linux 失败的核验、初始与 LOCAL WAL 的安全回收及压缩历史容量、严格／异步持续 1,000 笔/秒且端到端 P99≤20 ms。新候选完成完整 P0 后才考虑业务集成，不能宣布对外收尾。

### 以下为当日较早阶段记录

2026-12-04 21:38 当时结论：系统整体仍 **NO-GO**。十租户已经恢复报价和真实点价成交，Trade 双侧已完成原卷维护；Order A 正在逐台更新。长期历史容量和严格／异步持续 1,000 笔/秒、端到端 P99≤20 ms 均未验收。用户本轮明确不安排 Colima 全停及离线修盘，未清业务数据或建立平行业务环境。

### 现役 Common 与原卷恢复

现役合格 Common 为 `ec83070`／`3ef4f7f29ff91b1baf4173c185636d774582ee21f48362a089b0b75ba5e940d8`。两套见证及 Trade A/B 已更新。Trade B 的受控更新及 A 的轮转配置更新都通过 256 分区严格双副本、Home 128/128、两侧各 512 项 WAL／快照哈希相等，以及十租户全故障窗口真实报价、IOC 和成交连续性检查。Trade B 接管／自动回主为 61.743／476.552 秒；Trade A 最后一轮为 58.030／440.243 秒。仍不满足低恢复时延要求，不将这些时间写成性能合格。

Trade 两侧现已启用 256 MiB 自动轮转。21:33 进程内实读四个业务节点均为 256 角色、128 写分区、零恢复占用、零重启；Order A 当时仍是旧 `2ea538d6…`，Order B 为 `3ef4f7f2…`，Order 两侧轮转均为零。恢复真实成交并完成核账后，开始原卷 Order A 的 Common-only 更新及轮转配置；第一侧未完整通过前不更新另一侧。

### 22:08 补充：Order A 完成，但完整十租户故障窗口仍 NO-GO

原卷 Order A `ha-order-a-term-0sj0gbtd` 完成：新 A 加载 `3ef4f7f2…`、256 MiB 轮转，256 分区严格双副本及 Home 128/128，512 对 WAL／快照一致。四个业务节点现已统一相同 Common；B 的轮转仍为零。脚本接管阶段 119.585 秒、回主阶段 615.046 秒；TERM 请求到旧 A 退出另有约 20 秒，不能把阶段计时当作完整故障到恢复的端到端时间。

单租户门禁通过不代表十租户通过。补核全窗口后，NBZVNQ 新报价最大间隔 123.279 秒、点价请求 127.805 秒，W4ET7O 点价请求 110.138 秒，YOB6J3 报价 101.505 秒；全部发生在旧 A 离线后的初始接管阶段，未放宽原 100 秒连续性门槛。保持此轮完整业务验收 **NO-GO**，未立即推进 B。恢复后独立三分钟十租户 RUNNING／400 报价／277 笔唯一成交、分录配对无异常，仅证明当前服务恢复。

已准备 Order 分区索引优化 `3c775c5`，避免为单分区快照／替换遍历整台节点的全部去重记录。现役三份相关 class 与原基线 SHA 全部吻合；新补丁实际只变更两份 class，使用现役完整依赖的 11 项快照／保留／分区回归及 158 项方法／字段引用检查通过，原百万记录容量与内存验证保留。镜像 `d79ecf3905a07f109501bd7eeb041cf7ccff50cd9c7aeeb8a6ef5adda9947cd0` 保持所有其他业务类、Common、Shared、依赖及启动参数不变；**此时尚未部署，不能声称已解决接管停顿**。

维护工具新增显式 `--reviewed-class-overlay` 清单，用于同一完整合格 Common 上的精确业务 class 补丁。必须核对服务、原镜像、目标镜像、Common SHA、源码 SHA，以及每一份变更文件的旧／新 SHA；额外文件、删除、依赖变更及未列明变更均拒绝。默认 Common-only 约束保持，原角色／物理 ACK／隔离／回主／一致性门禁不变。六项新检查及十三项原资格／轮转读取检查通过。Robot 修复已在原 release 分支快进为 `dd3b0de`，Root 候选将固定此实际源码，避免继续依赖错误镜像标签。

证据：[Order A 原维护](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-order-a-term-0sj0gbtd/evidence.json) · [全十租户失败原件](/Users/kong/.opentradingcore/t554-retention-20261204/order-a-v3-all-tenants-continuity.json) · [精确停顿窗口](/Users/kong/.opentradingcore/t554-retention-20261204/order-a-v3-continuity-gap-details.json) · [恢复后业务](/Users/kong/.opentradingcore/t554-retention-20261204/order-a-return-profile-2140/business-steady-three-minutes.json) · [分区索引现役兼容性](/Users/kong/.opentradingcore/t554-retention-20261204/order-runtime-linkage/result.json) · [精确镜像核对](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index-qualified-image/build.json)。

### 22:30 归档代码缺口：初始及 LOCAL 历史仍被原始恢复链直接依赖

进一步对照现役相同 class 的代码，早期大文件滞留不能只归因于每轮扫描较慢。`CommonCertifiedStrictHomeHistory.compactOneRetiredStrictWal` 仅遍历 `homeSource` 的干净严格交接；`original.archived` 和 `rearmEvidence` 所代表的初始 E2／LOCAL 前缀未进入这条回收路径。初始前缀由 `CommonCertifiedFirstReadyE2Witness.reopenLocalHistory` 构造时也没有压缩归档位置，`readOriginalIntent` 仍直接打开原 `business.wal` 及旧 custody。

因此，当前后续严格轮次的实际回收记录不能证明初始大 WAL 也会自动回收。不能手工删原文件，否则历史核验及某些冷恢复会失去依赖。下一步须在独立 Common 证明：双侧原始签名、物理安装与已批准的镜像检查点能支持裁掉旧依赖；需要旧历史的消费者在保留期与水位范围内仍能读回原提交字节；损坏／缺证据、未提交尾、落后投影及中断重开均继续拒绝。现有检查点验真、retirement fence／coordinator 已有基础，但完整现役接线尚未完成。本项尚无生产代码改动或通过结论。

A 的索引补丁随后已完成原卷回主：112.978 秒接管阶段、663.302 秒回主阶段，512 对物理文件一致；不能据此认定恢复变快。完整十租户窗口仍有 NBZVNQ 报价 104.5 秒间隔，保留 NO-GO。恢复后十租户正常、400 报价、最近一分钟 116 笔唯一成交。完整核账的余额／持仓和 1,022,958 个前驱链接一致，但一次一致性快照中一个 SQL 资金投影游标落后，原检查保留 NO-GO；八次后续只读采样显示短暂落后 101–119 帧后自行追平，仍须用相同完整检查复核，未修改数据库或暂停 Robot。

源码已同步：Root `9a7473e5f75f06263611cbd5c98d6666a84928dd` 使用 Git Data API 保持原 tree／commit SHA 上传，再以原远端头为 lease 更新分支；Robot release 为 `dd3b0de7134008195f54c8e0693d717874c10d63`。新候选 run `47352175308` 正在执行，未正式发布。

### Robot 线上回归、错误与修正

原 Robot 在恢复后有两个租户无法稳定收敛到完整报价。确定性并发测试复现：报价恢复已撤销点价许可，较早发起的订单查询随后返回，却重新发布了许可。最初两版修复的构建基线判定有误：现役镜像标签仍写旧 `e8602dd`，其全部 70 个实际业务 class 却与 `e4fdf85` 重新编译结果逐字节相同。旧基线补丁调用了现役已不存在的五参数 `placeTape`，线上出现 `NoSuchMethodError`，报价正常也没有实际点价成交。两版均保留 **NO-GO**；先前对“排除未部署关闭功能”的判断被实际字节证据否定，不能继续沿用。

新分支 `t554/robot-live-abi-quote-tape-20261204` 的 `dd3b0de` 从实际 `e4fdf85` 基线应用原并发修复，保留现役开／平仓语义。只有四个 `RobotWorker*.class` 替换，其余业务类、依赖、启动参数、资源和原卷一致。131 项源码测试、使用现役完整依赖与混合 classpath 的同 131 项测试均通过；304 个方法／字段引用均可解析。相同检查在旧补丁真实复现一个缺失方法，不再只检查文件替换范围。

21:31:57 受控替换后，最近三分钟十租户 RUNNING、400 笔报价、208 笔唯一点价成交，十租户都有成交和资金分录，分录配对零异常。完整只读核账通过：22 余额、22 持仓、十个游标、859,722 个前驱链接均一致。该结果是现场业务恢复，**不是新 Robot 的 A/B 故障验收或长期稳定性证明**。更换时曾因 Docker 返回挂载清单顺序不同而触发严格数组比较，未启动替换进程即恢复原进程；确认各目的地、源和全部选项相同后改用按目的地比较，单独保留首次失败。

### 新 Common 恢复优化完成 P0，尚未部署

Common `bee0dd0a86b89f2ecdb31c29b7f8d8e7ee0cb958`／`2ea32eb9e9295749d838780dfbb39193d94d4b443c5ab7132a21ba28b76e4894` 已从头通过全部十五项前置阶段、25 项 Native 和完整双向重复 Home 门禁，资格读取器按冻结 JAR／原日志／原物理文件复核通过。安全阶段 368 项执行通过，另三项为既有外部历史跳过。本轮没有复用旧 JAR 的通过记录；首次资格中 LOCAL 探针在编码前遇刷新等待的失败仍保留。修正仅在原阶段期限内重试有类型的编码前刷新，编码后失败仍拒绝，未放宽十五秒租约或阶段时限。

生产变化只有 `CommonCertifiedLocalReplicaCatchup.class`：返回副本通过原 WAL Writer 以最多 64 条／4 MiB 批量落盘，最终仍核对完整头哈希、独立磁盘及原成员签名。34 项针对性检查通过。私有 8,192 条磁盘安装微基准由 206.144／224.578 ms 降到 41.583／67.756 ms，不能换算成业务 TPS／P99。**此 JAR 尚未部署到业务节点，P1/P2 和性能保持待验。**

### 归档执行正常，容量上限仍有缺口

原快照归档 timer active，最近核到 21:30:13 成功退出。Trade 两侧日志也有实际 `COMMON_RETIRED_STRICT_RAW_WAL_COMPACTED`，并非只有压缩任务完成：21:38 回看 75 分钟分别有 10／9 条原始 WAL 回收记录。但 P100／P126／P189／P116 的原 Epoch 2 大文件仍在，每侧约 258–284 MB/分区。后台每十秒只扫描一个分区，每次最多处理一段历史，256 分区一圈至少约 43 分钟；尚不能据较新小文件回收证明初始大历史或历史总量已受控。须继续核验原大文件、历史读取和冷恢复，以及已获批准的镜像检查点历史回收接线；不手工删除 WAL。

21:30 VM 数据盘约 174 GiB，总用量 93 GiB，可用 81 GiB。16 GiB VM 的可用内存约 3.8 GiB，但 7 GiB 交换空间几乎全部使用，仍有内存与恢复峰值风险。19:31:57 曾发生全局 OOM 杀旧 Trade B、Docker 自动重启；保留原异常，不算维护成功。随后增加临时 4 GiB swap，未修改 fstab，不能当作长期性能方案。Colima DNS 的原 resolver 悬空链接也已通过实际 DHCP DNS 修复，实时解析验证通过，**未验证重启持久性**。

GitHub run `47318477555` 的首次 Linux `coldIncompleteInstallFencesOnlyItsPhysicalReplica` 失败原件保留；未改代码的第二次诊断重跑已通过交易内核和 Linux AMD64／ARM64 新装阶段，打包阶段当时仍在执行。这不能证明原间歇故障已修复；当前最新 Mac Common／Robot 修复还未纳入最终发布清单，禁止直接发布成合格版本。

证据：[Trade B 完整维护](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-trade-b-term-2knpae4w/evidence.json) · [Trade A 轮转维护](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-trade-a-term-gr36jelv/evidence.json) · [新 Common 完整资格](/Users/kong/.opentradingcore/t554-retention-20261204/bounded-local-risk-probe-candidate/qualification/state.json) · [原镜像源码字节绑定](/Users/kong/.opentradingcore/t554-retention-20261204/robot-runtime-linkage/original-source-bindings.json) · [接口红绿检查](/Users/kong/.opentradingcore/t554-retention-20261204/robot-runtime-linkage/linkage-results.json) · [Robot 实际更新](/Users/kong/.opentradingcore/t554-retention-20261204/robot-quote-tape-v3-retry-roll/evidence.json) · [三分钟真实成交](/Users/kong/.opentradingcore/t554-retention-20261204/robot-quote-tape-v3-retry-roll/business-three-minutes.json) · [完整财务核验](/Users/kong/.opentradingcore/t554-retention-20261204/robot-quote-tape-v3-retry-roll/financial-cursor.json) · [实际原始 WAL 回收日志](/Users/kong/.opentradingcore/t554-retention-20261204/trade-raw-reclaim-log-observation-2138.json)。

### 此前候选形成和资格检查记录

Common `c4d76553fb431011443a51512aa9c88817cde6f9` 只优化纯文本清单解析：保留原单份快速命中，增加最多十六份已通过完整规范格式核对的不可变结果，按完整字符串比较、淘汰旧项；标识符按原 `[A-Za-z0-9_.-]{1,96}` 做等价 ASCII 扫描，减少临时正则对象。该缓存不保存任何租约、签名、证明结论或授权，原会话、Watch、版本、物理证明和 ACK 检查不变。未调整十五秒租约、旧主隔离、恢复时序或完整用例时限。

50 项定向检查通过。新检查覆盖全部 UTF-16 单字符、长度边界及空值与原正则的等价性；交替历史清单在旧版本实际失败，新版本通过，同时验证不可变结果、真实 String 哈希碰撞、非规范头、非法状态和非 ASCII 标识符继续拒绝。完全相同的最终探针 class／输入在旧、新冻结 JAR 上比较：800 次交替读取八份 256 分区清单，分配量由 340,601,824 降至 41,912 字节、线程 CPU 由 100.694 降至 0.402 ms；800 份不同清单由 341,631,144 降至 234,098,312 字节、CPU 由 128.492 降至 88.242 ms。它只是解析微基准，不能换算成集群回主时间或交易吞吐／P99。

冻结 JAR：`3ef4f7f29ff91b1baf4173c185636d774582ee21f48362a089b0b75ba5e940d8`。`manifest-parse-candidate` 于 17:45:51 从头运行全部资格，不复用不同 JAR 的检查；新物理结果目录为 `manifest-parse-physical`。现役 Order／Trade 未更换。上一轮明确失败和原日志均保留；下面的阶段通过记录不代表完整资格通过。

18:37，对照已确认测试 DEBUG 包格式化开销后，原 `manifest-parse-candidate` 的完整物理演练被明确中断，保留 NO-GO／中断原因及所有原数据，不记作完整物理失败或通过。它的十五项前置阶段已全部成功，现役业务进程未停止。`manifest-warn-candidate` 冻结 Common `ec83070`，与 `c4d7655` **整个生产 JAR 字节完全相同**，唯一源码差异为测试资源 `src/test/resources/log4j.properties`，没有改 Java 断言、时限或生产配置。

新资格仅复用同一 JAR 已通过的十三项非编译前置结果，保留父记录／日志／源码清单 SHA；重新编译测试、执行全部原探针结果检查，并从头执行 25 项 Native、混合中断返回、正常双向接管与重复回主。资格读取器只允许这份五项属性完全匹配的 WARN 控制台配置；静音、删除配置、其他输出器或额外属性均被拒绝。原 JAR／生产源码改变、缺检查、日志篡改、测试删除、尚在运行或嵌套继承仍被拒绝，八项发布资格检查及新增子场景通过。完整新物理门禁通过前保持禁止部署。

证据：[相同 JAR／唯一测试资源差异](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-warn-identical-jar-review.json) · [原私有演练中断记录](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-private-qualification-superseded.json) · [资格复用约束检查](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-optimization/logging-fixture-reuse-tests.log)。

原完整 Native 最终执行 25 项，一项在证据保存时失败：新增延迟业务探针与原索引压缩用例共用同一目录。测试修正 `fada6ad` 给延迟场景单独目录，保持禁止覆盖原签名；两项在同一 JVM、同一证据根目录下均通过。发布读取器要求两轮通过标记，并分别校验两份原始 WAL、双侧签名投票、压缩索引、实际历史读取和冷启动回执，不接受只保留一份结果。两份独立物理证据核验通过，发布资格单元检查八项通过。此修正仅消除测试输出冲突，不能抹去原回主超时。

证据：[原始解析回归失败](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-optimization/original-parser-red.log) · [50 项定向检查](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-optimization/optimized-parser-targeted-tests.log) · [同探针对照](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-optimization/final-comparison.json) · [两场景同 JVM 验证](/Users/kong/.opentradingcore/t554-retention-20261204/fixture-evidence-isolation-pair/state.json) · [两份物理证据核对](/Users/kong/.opentradingcore/t554-retention-20261204/fixture-evidence-isolation-pair/physical-evidence-verification.json) · [新完整资格](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-candidate/qualification/state.json)。

### 展开恢复采样：区分清单解析与 ZooKeeper DEBUG 格式化

进一步展开原 `d048f4cd…` 诊断的完整调用栈，不能把所有正则和字符串复制样本都算到清单解析：主要热点实际还包含 `ClientCnxn.Packet.toString → String.replaceAll`、`GetDataResponse.toString → CsvOutputArchive → Utils.toCSVBuffer`。同一冻结测试 classpath 的独立日志核对为根级 DEBUG、零输出器、ZooKeeper DEBUG 开启，即使没有输出，仍可支付大量数据包字符串构造成本。该结果不证明现役 Order／Trade 使用相同日志配置；现役镜像捕获持锁和长 GC 暂停证据仍有效。

原 JAR／原完整 Home 场景的有限采样诊断于 17:59 完成，通过双向 SIGKILL、256 对 WAL 和快照、第三次崩溃和重复回主：接管 111,608／146,825 ms，回主 633,284／300,471 ms。该诊断不是正式资格，原完整门禁的超时与 NO-GO 保留；它说明同一版本完成时间对并发负载敏感，不能宣称稳定达标。新 `3ef4f7f…` 正式资格已通过 368 项安全检查（另三项原有外部历史跳过），仍按原日志配置和原时限继续。

同一旧 JAR、同一原用例和时限的有限对照已完整通过，仅为私有演练 JVM 显式配置 WARN 和控制台输出器，保留 Common 原直接错误诊断及所有断言。包含第三次崩溃、重复回主和跨 Epoch 历史读取，总耗时 965.079 秒；原诊断为 1,753.088 秒。双向接管分别 116,006／69,514 ms，回主 193,584／215,159 ms。原、新两次后台负载不同，不能据单次样本换算成生产性能提升比例；两侧 256 对 WAL／快照一致。没有修改正式资格环境或现役日志级别。

一分钟 Java 执行样本中，原 A/B 分别 741/1,003、572/873 条包含 ZooKeeper 数据包格式化，WARN 对照两侧均为零；清单解析仍分别有 162/315、168/319 条样本，因此日志与纯解析是两个独立开销。Common `ec83070` 仅添加测试资源中的显式 WARN 控制台配置，50 项控制／调度检查重新通过；生产库 JAR 及应用日志配置不变。本轮正式资格仍使用冻结的 `c4d7655` 测试配置，18:19 全部十五项前置阶段通过后开始 25 项 Native 和完整 Home，不据诊断覆盖原 NO-GO。

GitHub 构建 `47298823474` 的加密诊断也确认 Native 25 项中仅延迟探针发生同一证据目录冲突，尚未进入后续 Home／镜像构建。当前发布提交 `9f650c0` 已包含目录分离和双份物理证据读取修正；候选构建仍须完成，不把其他组件构建成功称为交易核心通过。

证据：[完整热点栈](/Users/kong/.opentradingcore/t554-retention-20261204/recovery-full-home-profile/survivor-hot-stacks.tsv) · [原日志配置](/Users/kong/.opentradingcore/t554-retention-20261204/recovery-full-home-profile/original-classpath-logging.txt) · [原时限完整诊断](/Users/kong/.opentradingcore/t554-retention-20261204/recovery-full-home-profile/state.json) · [日志唯一变量对照](/Users/kong/.opentradingcore/t554-retention-20261204/recovery-warn-logging-comparison/state.json) · [样本归因对照](/Users/kong/.opentradingcore/t554-retention-20261204/recovery-warn-logging-comparison/sample-comparison.json) · [WARN 配置 50 项检查](/Users/kong/.opentradingcore/t554-retention-20261204/manifest-parse-optimization/warn-fixture-targeted-tests.log)。

## 前一候选：分区唤醒回归通过，完整回主超时，禁止部署

17:25，`f216ce7`／`d048f4cd…` 的正常完整 Home 场景未能在原 660 秒内达到 `a-bound-home-strict`，已明确失败。原测试终态清单为 251 严格 READY、194 个 READY 分区在原 Home；P066–P070 停在 E5 RECOVERING，两侧及见证仍存活。截止前最后一份只读观察为 249 严格 READY／192 Home，与稍后保留的终态清单分别记录，不能把关闭过程中的后续进展追认为按时通过。此前通过的中断返回、独立分区唤醒和 WAL 回收场景均保留，但不能替代本次完整失败。17:43:20 协调器收束为 NO-GO，Native 25 项中另有一项证据保存冲突，修正与独立验证见上；不构建、不部署该候选。

正在对同一冻结 JAR、原完整 Home 用例做有限 JFR 诊断，保留原断言和时限，采样对象仅为独立 Common 测试 JVM。源码复核同时发现恢复调度仍将部分 Home 发起排在整批 LOCAL rearm 之后；这是待验证的串行阶段线索，不视为完整根因，也未据此直接改恢复规则。没有更换或停止现役业务进程。

证据：[原完整 Home 失败摘要](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-home-failure-summary.json) · [原 Home 日志](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-physical/home-faults.log) · [有限采样诊断状态](/Users/kong/.opentradingcore/t554-retention-20261204/recovery-full-home-profile/state.json)。

进一步增加了控制层单元用例，模拟“一份证明已通过、同批另一份仍被挂起”的固定顺序。`a01ff06`／`0036ab88…` 仍只在整个 Future 结束后通知控制线程，已核验的分区未能在 1.5 秒内进入原授权批次。该候选的独立完整测试于 16:18 被明确终止并保留 NO-GO／中断原因，未执行其剩余门禁，不写作完整物理测试失败或通过；十租户业务进程没有停止。

Common `f216ce7` 改为每个分区的原签名核验成功、正向缓存实际接收该证明后，就调用原合并控制唤醒；不等待同批其他分区。原控制线程完成原授权批次安装后，即使清单 generation 未变，只要已认证的 READY 分区数发生变化，也通知原恢复线程继续。两处都是调度提示：尚未核验的分区继续被排除，失败／过期 Watch／断开的旧会话不能触发授权，全部物理 ACK、签名、Epoch、隔离与 15 秒租约规则保持原样。

35 项相关检查通过。随后将异步测试的等待条件收紧为同时观察“原授权已安装”和“恢复唤醒回调已执行”，避免测试线程抢在提示执行前读计数；最终控制层 24 项重新执行全部通过。同一份最终编译测试 class 在三个 JAR 上对照：无完成通知版本失败三项，整批完成通知版本仅在新独立推进场景失败，新分区通知版本四项全部通过；拒绝证明不产生立即重试循环。新完整安全清单也纳入该控制层测试类。

最终冻结 JAR 为 `d048f4cd22f3a149735a53a0498d8b6952156cdceaaa807d80b1f712e4231fcc`，新资格目录 `partition-proof-wake-candidate` 从头执行全部检查，不复用不同 JAR 的资格。旧业务镜像继续运行，尚未构建或部署新的 Common-only 业务替换镜像。此前 `0036ab88…` 的中断返回定向场景已通过，但耗时约八分十六秒，不能据局部唤醒测试宣称完整恢复已变快；`d048f4cd…` 的定向及完整门禁阶段结果见下文，完整资格尚未终结。

16:02 只读磁盘观察：四节点原始业务 WAL 约 10.4 GiB，累计提交索引约 4.1 GiB；最大旧轮原始 WAL 为 284,033,361 字节，超过 256 MiB。存在快照／其他 gzip 文件及少量压缩 WAL，不等于活跃大分区和全部历史已实现长期限容。本轮继续保留业务数据，禁止用手工删除代替 Common 回收验收。

证据：[整批通知缺口原回归](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-partial-progress-red.log) · [旧独立测试终止记录](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-wake-superseded-private-qualification.json) · [35 项检查](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-partition-progress-targeted-tests.log) · [最终控制层 24 项](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-partition-progress-reviewed-control-tests.log) · [同 class 三版本对照](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-completion-final-same-class/comparison.json) · [当前完整资格](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-candidate/qualification/state.json) · [当前中断返回定向验证](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-interrupted-home/state.json) · [现役磁盘观察](/Users/kong/.opentradingcore/t554-retention-20261204/live-storage-during-proof-wake-qualification.json)。

### 当前候选定向通过与原版本性能基线

`d048f4cd…` 的原中断返回定向场景通过，256 Home、256 对 WAL 和快照一致；完整用例从 16:26:50 至 16:38:57，约十二分七秒，保留原分阶段时限。只读控制观察同样记录到 256 严格 READY／256 Home；控制观察不是物理验收。该段用例包含初始化和返回节点再次中断，不能用总耗时直接当作某一次接管延迟，也不能和不同中断起点的八分钟用例直接比较。恢复仍为分钟级，尚无速度达标结论。完整资格已通过 366 项安全检查，另三项既有外部历史跳过；剩余完整物理门禁继续执行。

16:37 的一分钟 JFR 采样针对现役原版本：Order 仍为 `2ea538d6…`，Trade 为 `b7b33c83…`，没有施加额外报单压力。四个 JVM 都使用 G1；Order 最大堆各 1.75 GiB、容器各 2.75 GiB，Trade 最大堆各 3 GiB、容器各 4 GiB，各容器 CPU 上限 4 核。G1 暂停结果分别为：Order A 37 次／累计 4,175.99 ms／最长 247.89 ms，Order B 20 次／1,721.69 ms／134.43 ms，Trade A 25 次／4,090.73 ms／417.91 ms，Trade B 21 次／2,665.47 ms／327.59 ms。该观察足以说明当前负载仍有明显长尾来源，不是吞吐量或端到端 P99 的验收。

采样同时观察到 Trade 分区锁竞争，单次最长约 5.9 秒；调用栈包含镜像捕获、回执索引解码和结算证明标识构造。Order A 的执行采样中近期回报去重缓存的线性扫描也占据明显位置。以上是定位线索，不能仅凭采样把整个等待时间归因于某一个锁持有者。Java 文件 I/O 事件会包含运行时暂停及可能重叠的线程时间，未将累计时间当作物理 fsync 服务时间。现役数据、日志已经映射至 Docker 卷；后续优先核对镜像构建的分配与锁占用、缓存扫描及真实 ACK 等待，再决定资源或代码调整，不盲目扩大堆，也不在本轮重启 Colima。

证据：[当前候选定向结果](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-interrupted-home/state.json) · [只读分阶段控制观察](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-observer/observer-1.jsonl) · [原版本采样版本与时间](/Users/kong/.opentradingcore/t554-retention-20261204/baseline-business-perf-before-f216-deploy/recordings.json) · [GC 与资源上限](/Users/kong/.opentradingcore/t554-retention-20261204/baseline-business-perf-before-f216-deploy/gc-resource-summary.json) · [采样栈摘要](/Users/kong/.opentradingcore/t554-retention-20261204/baseline-business-perf-before-f216-deploy/metadata-summary.json)。

### 17:14 进度：完整物理门禁未终结，十租户持续成交

本轮完整门禁的中断返回场景已产生原物理通过标记：256 Home、256 对 WAL 和快照一致，原签名阶段自动续接。Native 场景已通过连续轮换、原始 WAL 回收期间的正式 Registry 历史读取、累计索引压缩后两侧冷重放和新双副本提交；其余场景及正常双向 Home 门禁仍执行中，不能据部分标记提前构建或部署。观察器仅只读独立物理测试的私有命名空间，不修改现役租约或清单。

现役只读业务复查为 `PASS_LIVE_BUSINESS_NOT_HA`：十个 Robot、400 笔报价、五分钟 785 笔唯一成交，十租户均有成交，资金分录配对异常为零。17:10:56 快照归档服务成功退出；Docker 数据盘剩余约 110 GiB。以上均不替代 HA、长期回收及性能验收。用户已明确本轮不停机，文件系统离线维护未执行。

17:19:59 再核对进程内真实授权：四节点各 256 个有效角色，零恢复占用，容器重启计数均零。Trade 两侧各 128 写角色；Order 仍为 A 212／B 44，未回到 Home 128／128，不能报告集群完成。加载的 Common 字节与此前记录相同；Order A 轮换仍为零，其他三节点仍为 256 MiB。Order B 身份与原失败恢复记录一致，下一步仍须在新完整 P0 通过后先修复 B，不能以当前可成交替代回主验收。

同一 Order B 数据卷仅用新临时文件进行小样本落盘基线，完成后删除探针文件，未修改业务文件。100 次 4 KiB 追加并 `force(true)` 的中位数为 1.982 ms、样本 P99 为 4.610 ms；该结果只说明基础落盘耗时，不能作为交易 P99 或磁盘长期尾延迟保证。现役 Common 的 WAL 和累计提交流均保留原 `force(true)`。另一组 `force(false)` 因顺序与背景负载不同，不作两种模式的优劣推断。

继续解析同一份既有 JFR，未增加现役录制或报单压力：最长 5,915 ms 的分区锁等待来自撤单释放预占路径；事件记录的前一持有线程，在该等待区间的多次 CPU 样本位于 `TradeExecutionReceiptIndex.scan/decode → ExecutionDeduplicator.snapshot → TradeBusinessSnapshotCapture.captureDomain` 和镜像编码。另一段 548 ms 等待的前一持有线程样本位于镜像封存、校验、发布指针。源码也显示 Trade 外层业务锁包住完整镜像捕获和封存调用，Common 内层提交屏障覆盖捕获、编码、写盘及物理头复核。该关联支持优先缩短镜像路径的临界区和对象分配，不能把采样的前一持有者当作整段持续占锁证明；同分区增加请求线程不能绕过这两层串行边界。当前冻结候选未加入快照接口或业务改造，后续须保持不可变镜像与认证水位一致再独立验证。

证据：[本轮完整物理日志](/Users/kong/.opentradingcore/t554-retention-20261204/partition-proof-wake-physical) · [17:14 十租户只读业务](/Users/kong/.opentradingcore/t554-retention-20261204/business-progress-1714.json) · [同数据卷落盘基线](/Users/kong/.opentradingcore/t554-retention-20261204/data-volume-fsync-baseline/result.json) · [前一持有线程的采样关联](/Users/kong/.opentradingcore/t554-retention-20261204/baseline-business-perf-before-f216-deploy/trade-a-lock-owners.txt)。

## 前一候选：后台证明整批完成后唤醒原控制线程，未取得完整 P0

Common `a01ff06` 修复另一处独立调度缺口：异步物理证明完成后，原控制线程没有得到通知，必须等待定时续租才能将新分区加入原认证批次。现在仅在核验成功／分区正向证明取得进展后，于 Future 完成时调用已有合并 `wake()`；仍由原续租流程重新检查完整证明、会话、Watch、Epoch 与租约，再安装授权。失败、取消、旧会话及过期 Watch 不触发立即重试。没有新线程、计时器、证书、恢复协议，也没有修改物理 ACK 或 15 秒租约。

定向对照使用完全相同的已冻结测试 class：设定十秒周期，释放被挂起的测试核验回调后，旧 `b4bb039f…` 在 1.5 秒内仍缺少新授权，两种原控制路径均失败；新版本两种路径均及时完成。另检验拒绝的证明不会生成立即重试循环，保持该分区不可用和其他分区可用。34 项相关检查通过，零失败、零跳过。最终冻结 JAR 为 `0036ab8874a88bb1345bb17fce5382b0be67f820f736d2f8b6c328c04d9905a9`，与已审阅编译类核对；正在从头执行完整资格和原中断返回的定向物理复测，**未部署现役**。局部唤醒测试不能代替整套恢复速度或交易 P99。

此前索引回收场景的间歇失败另有测试预期值问题：失败现场的异常录制在 15 秒内捕获 278 次旧测试重新打开已回收原始 WAL；此前同一个业务循环已通过正式 Registry 读出压缩历史。轮转测试现在在原 E2 严格 ACK 的 after-commit apply 后保存原已确认业务镜像，保留 B 对原双份 WAL／签名的独立审计、旧原件的捕获与两侧比较，以及回主后的新 quorum 提交和双方冷重启。新增确定顺序用例先做两次真实当前历史读取，再等双方实际回收原 WAL，最后才发起 Home 业务探针。相同产品 JAR、相同时限下，旧预期读取失败，修正后全部检查通过。第一次编写该延迟用例时漏掉回收前读取计数，绿色预期变体也失败；原失败保留，补上真实读取后才得到有效红／绿对照，没有伪造计数或删掉断言。

原 `b4bb039f…` 完整资格已于 15:38 正式 NO-GO：24 个 Native 场景一项失败，原中断返回的 660 秒 Home 窗口也失败。截止清单中 124 个 A Home 已严格 READY、128 个 B Home 已严格 READY，另四个分区恢复未完成。事后离线可核验这四个分区的旧严格 Epoch 证明，不代表它们当时已完成新轮激活；清单先采集、随后结束各进程和复制磁盘证据，不能把后来出现的投票倒推为截止前可用。所有失败保持原样，当前调度修复的完整结果仍待验证。

证据：[同 class 新旧 JAR 对照](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-completion-final-same-class/comparison.json) · [34 项检查](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-wake-reviewed-tests.log) · [原始文件回收顺序红／绿对照](/Users/kong/.opentradingcore/t554-retention-20261204/rotation-ack-oracle-regression-reviewed/state.json) · [新候选完整资格](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-wake-candidate/qualification/state.json) · [原中断返回定向物理复测](/Users/kong/.opentradingcore/t554-retention-20261204/control-proof-wake-interrupted-home/state.json)。

## 2026-12-04 15:00 当前结论：一致发布读取修复仍在完整资格检查

用户本轮明确保持服务运行，Colima 离线修盘后置；未停全机、清数据或部署未合格候选。现役 Order 仍为 `2ea538d6…`，Trade 为原 `b7b33c83…`，完整 Home 和长期容量验收均未完成。

上一候选 Common `fe17338`／`3d2e98b0…` 的定向重复 Home 虽通过，随后完整资格仍为 **NO-GO**：被中断的返回节点未在原 660 秒窗口内完成 Home；24 项 Native 场景还存在一项跨多次轮转重开旧历史失败。失败记录保留，不用定向通过替代整轮资格，不扩大租约或验收窗口。

进一步发现控制读取可能把一次发布的 manifest 与另一次发布的分区索引拼在一起：读取两者之间，其他分区的正常发布改变了 ZooKeeper ZXID，导致本分区被误判为发布断裂。Common `a71c268` 将现有读取改为有界的一致配对读取，实际客户端核对同一发布的 ZXID，消费端沿用原会话、命名空间、版本及分区签名判据；持续无法读到一致配对或证据被改写仍拒绝。没有增加恢复协议、证书、写通道或放宽 ACK／隔离校验。

同一个真实 ZooKeeper 回归测试 class，旧 `3d2e98b0…` 失败，新冻结 JAR `b4bb039fd2d4f9c352701d88cdada0a0573fd0fcedfac19a3a0d3a117294ed6a` 通过；31 项针对性测试通过。原中断返回场景的定向物理复测也已完成：真实终止返回中的 A，经只读等待见证后自动恢复 256 Home，256 组 WAL 与快照均相等。新 JAR 正在重新执行全部独立资格检查，当前 342 项安全检查通过（另三项既有外部历史跳过）、两类分区隔离、四类冷启动及前两类在线 LOCAL 检查通过；完整 Native 与双向重复 Home 尚待完成。**仍未取得 P0，不构建或部署业务替换镜像。**

14:24 业务复查为 NO-GO：十租户仍有成交，资金分录配对零异常，但 NBZVNQ 的 Robot 降级，只有九个 Robot 正常补价。该租户报告 `ORDER_COMMON_CANCEL_TRADE_RELEASE_NOT_CERTIFIED`／`TRADE_PREPARED_BUSINESS_COMMIT_FAILED`。14:59 用现有做市账户对其一笔旧报价走正常认证撤单，24.95 ms 返回成功，订单从活动列表消失；该单成功不能证明 Robot 的其余撤单或整个租户已恢复，继续保留降级状态与异常诊断。

证据：[旧候选整轮失败](/Users/kong/.opentradingcore/t554-retention-20261204/physical-completion-wake-candidate/qualification/state.json) · [同 class 新旧 JAR 比较](/Users/kong/.opentradingcore/t554-retention-20261204/paired-publication-fixed-api-regression/comparison.json) · [中断返回定向物理复测](/Users/kong/.opentradingcore/t554-retention-20261204/paired-publication-interrupted-home/state.json) · [新候选完整资格](/Users/kong/.opentradingcore/t554-retention-20261204/paired-publication-candidate/qualification/state.json) · [正常撤单诊断](/Users/kong/.opentradingcore/t554-retention-20261204/trade-cancel-exception-diagnostic/latest-normal-cancel-result.json)。

### 本轮完整门禁再次失败，现役十租户已恢复

新 `b4bb039f…` 在完整 Native 门禁中通过了上一轮失败的连续轮转／两轮历史保留，但 `retiredCumulativeIndexRebasesWithLiveVotersAndColdReplay` 又缺少 `a-home-business-proof`；完整 Home 的原 660 秒窗口也再次失败。两处均保留原断言、原时限与原失败，候选不能部署。现场仍没有更换任何业务进程。单独启用既有控制诊断的同一个索引场景连续三次通过，不追认整轮资格；继续核对间歇性故障中控制授权与物理 WAL 激活之间的等待，尚未证明新的根因。

正常认证撤单诊断之后，NBZVNQ 的现有 Robot 重试补回 40 笔报价。随后五分钟只读业务核对为 `PASS_LIVE_BUSINESS_NOT_HA`：十租户、十个 Robot、400 笔报价、866 笔唯一成交、资金分录配对零异常。该恢复过程包含前述一笔人工发起的正常做市账户撤单，不能写成完全无人介入的故障验收。异常栈诊断只在私有文件保留原始录制，对外仅提取静态前缀、类型与栈；Java 异常构造事件本身不证明业务请求已抛出失败。

完整财务游标检查首次因未取得完整查询证据而 NO-GO。保留原 120 秒失败后，用相同只读事务和全部原一致性条件作独立诊断，工具等待上限设为 360 秒，实际 77.927 秒完成：22 余额、22 持仓、十个游标、560,223 个前驱链接均一致；没有放宽财务判据或修改服务超时。15:10:50 原快照归档服务成功退出；Colima 数据盘随后可用 123,692,048,384 字节。归档执行成功与该次财务通过都不能替代失败的 Common 故障门禁或证明长期容量有上限。

证据：[本轮 Native 原日志](/Users/kong/.opentradingcore/t554-retention-20261204/paired-publication-physical/native-faults.log) · [本轮 Home 原日志](/Users/kong/.opentradingcore/t554-retention-20261204/paired-publication-physical/home-faults.log) · [三次独立诊断](/Users/kong/.opentradingcore/t554-retention-20261204/paired-index-control-debug/state.json) · [十租户恢复后业务](/Users/kong/.opentradingcore/t554-retention-20261204/business-after-nbzvnq-retry.json) · [财务原失败](/Users/kong/.opentradingcore/t554-retention-20261204/financial-after-nbzvnq-retry.json) · [同条件完整财务诊断](/Users/kong/.opentradingcore/t554-retention-20261204/financial-after-nbzvnq-diagnostic.json) · [诊断时间范围](/Users/kong/.opentradingcore/t554-retention-20261204/financial-after-nbzvnq-diagnostic-meta.json)。

## 2026-12-04 现场回主参数缺陷：修复及重新资格检查

第一轮候选 `041f133`／`2ea538d6…` 于 09:34 完成全部独立资格检查，但业务集成后发现此前未覆盖的**非空中间严格 Epoch**。Order B 维护时的回主观察停在 169/256；后续实读两侧实际角色均为 256，写角色为 A 212、B 44，零恢复占用，十租户仍在报价成交。它保持严格双副本服务，但没有达到规定的 Home 128/128，不能报告滚动更新或稳定性验收完成。两侧 Order 与见证为 `2ea538d6…`；Trade 两侧仍为原 `b7b33c83…`。Order A 的轮转阈值为零，Order B／Trade 两侧为 256 MiB，尚未完成统一配置。

根因是第一轮新增窗口范围检查与旧调用参数不匹配：LOCAL 追平允许总计 65,536 条，回主预检却把这个总量传给严格复制的单批窗口检查（最多 4,096）。空提交头跳过检查，此前静止流量的独立演练没有触发。Common `19a799f` 改为复用现有严格恢复源的 `maxWindow/maxBytes`，移除回主路径中多余字段和构造参数，不扩大原安全边界、不改 ACK、签名、租约或 Epoch 判据。冻结新 JAR 为 `753b367f2be977a47e27e3ded734015bfd0e4ef31ca92b516f2b8562717bdf36`，尚未部署。

原“正常关闭并自动恢复”演练已加强：P128 从 LOCAL 重新成为严格双副本后，先真实提交一笔不透明字节，再允许尝试回主；回主后必须从正式 Registry 按原 E4 坐标读出同一笔，并保留两侧原 WAL／累计提交索引。旧冻结 JAR 已真实复现 `Common physical recovery window is out of bounds` 并按原门禁失败；新 JAR 的同场景定向演练及原字节复核均通过，两侧实际角色各 256、写角色各 128，保持不同会话并稳定存活。该轮前置资格检查通过，完整物理门禁随后出现下节说明的测试时序失败；修正测试后已在新目录重跑，现场仍未部署。发布脚本补充前一版完整资格、原进程身份及失败记录核对，允许从原失败的严格中间位置重新更新；Common 仍自主执行所有状态变化。

Order 请求号容量已在两侧原配置调为 1,000,000，24 小时保留及原过期发布保持启用。旧 B 在 A 维护期间恢复了超过旧 200,000 上限的记录，会限制新单，未因此淘汰记录。第一台 A 已恢复全部双副本且 512 组物理文件一致，但连续 Robot 门禁因一个租户 132.7 秒报价间隔超过 100 秒而失败，原失败保留。接管／回主分别耗时约 127／456 秒，性能与连续性仍需修复，不能用容量提升替代验收。

10:40 快照归档定时器 active，最近一轮成功压缩 21 份镜像、释放 207,192,064 字节，两服务各 256/256 严格 READY 可处理。Mac 可用约 94 GiB。最近业务窗口十租户 RUNNING、400 笔 Robot 报价、730 笔唯一成交、资金分录配对零异常。这些只读观察不替代故障验收；gzip 历史最终回收和 Trade 回执 TTL 仍未完成，长期总容量尚未有上限。

证据：[A 原维护及业务失败](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-order-a-term-5cael09_/evidence.json) · [B 原失败维护](/Users/kong/.opentradingcore/mac-demo-20261203-221530/ha-order-b-term-s24aczp5/evidence.json) · [现场实际角色](/Users/kong/.opentradingcore/t554-retention-20261204/after-stall-census) · [旧 JAR 非空 E4 回归诊断](/Users/kong/.opentradingcore/t554-retention-20261204/nonempty-home-regression/old-jar-live-regression) · [新冻结候选](/Users/kong/.opentradingcore/t554-retention-20261204/strict-home-bounds-candidate)

### 非空中间 Epoch 门禁的测试时序修正与证据复用

`19a799f`／`753b367f…` 的第一次完整物理门禁失败于正常关闭场景：返回 B 时 P128 尚未被接管，仍可合法停留在原 E2，新增测试却提前断言它应有 E4 探针，导致测试进程异常退出。失败目录保持 NO-GO，未部署。Common `934c744` **仅修改两个测试文件**：先等待 A 对 P128 返回真实 E3 LOCAL 回执，再允许测试监督器启动 B，随后取得 E4 原双副本回执、E5 Home 回执并通过正式 Registry 读回 E4。探针重试在测试状态机中幂等，普通重复载荷仍可见；八项探针回归及修正后的完整定向场景通过，实际角色两侧各 256／写角色各 128。

新冻结候选 `strict-home-claimed-fixture-candidate` 的产品 JAR 仍为完整相同的 `753b367f…`。资格工具只允许在生产 JAR／源码完全一致、差异限于这两个测试文件、原安全／冷启动／隔离／在线检查均已成功且原记录已终结的情况下，复用原 13 项前置检查；新目录保留原日志字节、数据证据与父记录 SHA，新编译测试及八项受影响探针检查重新执行，**完整双向物理故障门禁全部重跑**。不沿用失败物理结果，不修改原 NO-GO，不接受不同 JAR、生产源码变化、缺项、日志修改或删除原测试。发布读取时再次核验继承关系，最终物理门禁未通过不能构建业务替换镜像。相关发布校验 35 项回归通过。

证据：[原完整失败](/Users/kong/.opentradingcore/t554-retention-20261204/strict-home-bounds-candidate/qualification/state.json) · [修正后定向场景](/Users/kong/.opentradingcore/t554-retention-20261204/nonempty-home-regression/claimed-predecessor-evidence-live-poison/graceful-shutdown) · [同 JAR 新一轮完整验证](/Users/kong/.opentradingcore/t554-retention-20261204/strict-home-claimed-fixture-candidate/qualification/state.json)

### 完整回主时限失败与物理完成后的调度修复

同 JAR 重跑的原完整 Home 场景于 12:42 未能在原 660 秒窗口完成 A 首次回主。原记录保留失败，不部署该候选：终态 250 分区严格 READY，其中 85 个已回 A；P081、P086–P090 六个处于恢复，其他待回主分区仍由 B 严格服务。A 的 33 次原进度样本持续从 LOCAL 追平推进到 Home；缺少签名／镜像的重试错误不能单独解释为数据已丢失，也不能据仍有进度追认通过。

代码检查发现，LOCAL 重新成为严格副本和 Home 物理角色激活完成后，调度器移除待办，却没有像已有 retained-owner 完成路径一样唤醒合并工作线程；这些本地完成步骤不产生新 ZooKeeper 事件，后续分区可能等待下一次轮询。Common `fe17338` 仅在这两处真实完成后调用已有 `wake()`，保留单工作线程、合并队列、八个恢复槽以及全部 ACK、租约、Epoch 和签名判断，不对等待凭据的失败循环自唤醒。七项原调度单测通过；新冻结 JAR `3d2e98b049b28f10d16f6f61e710d43584ee607ee945f6f3b6cac9b35dbb0834` 正在按原断言、原时限执行双向接管和重复回主的独立物理场景，收益和完整资格尚未确认，现役未部署。

上一轮 `753b367f…` 于 12:56 完成：24 个 Native 场景全部通过，完整 Home 场景仍因前述超时失败，整轮正式 NO-GO。新 `3d2e98b0…` 的定向场景于 13:13 完整通过：双向真实 SIGKILL、自动回主、256 组 WAL／256 组快照相等、旧历史原坐标重开、第三次终止及重复回主全部通过；接管约 109,864／138,629 ms，回主约 516,362／271,573 ms。这仅是原时限内的局部进展，恢复速度仍偏慢，不代表性能、Robot 连续性或完整 P0 通过。新产品 JAR 的所有前置检查与物理门禁已在新资格目录重跑，不能复用旧 JAR 资格：341 项安全检查通过、另三项既有外部历史跳过，96 MiB 堆大历史、历史前缀及三类冷启动也已通过，其余阶段仍在运行。

12:49 原集群只读业务复查：十个 Robot、400 笔报价、五分钟 778 笔真实成交，十租户均有成交及资金记录，记账配对异常为零；结果范围为 `PASS_LIVE_BUSINESS_NOT_HA`。快照归档服务 12:41 成功退出，仍不代表所有历史可无限期自动限容。整机维护继续后置。

证据：[原时限失败摘要](/Users/kong/.opentradingcore/t554-retention-20261204/strict-home-claimed-fixture-home-failure-summary.json) · [物理完成唤醒候选](/Users/kong/.opentradingcore/t554-retention-20261204/physical-completion-wake-candidate) · [原时限定向物理复测](/Users/kong/.opentradingcore/t554-retention-20261204/physical-completion-wake-focused-home/state.json) · [现役十租户复查](/Users/kong/.opentradingcore/t554-retention-20261204/business-during-home-repair.json)

### 已资格检查的 Common 升级版本：压测入口核对

原压测入口默认绑定首次安装的 `common-release.env`。保留这个默认检查和原始安装记录，为下撤单、真实成交、多租户／多品种及 Robot 持续流量入口增加显式 `--qualified-common-images /绝对路径/images.json`：沿用现有完整资格读取器检查 JAR、源码版本、物理 seal、原业务基础镜像、命名空间和资格记录 SHA；实际四个业务容器必须同为该清单的 Common-only 镜像，并分别核对容器内 JAR 字节，见证也必须匹配，不能混用维护期间的版本白名单。报告同时记录新版本和最初安装版本，分区复制通道的源码说明取自本轮已验证源码。该参数不修改 ACK 策略、角色、数据或原安装记录。

四项新升级压测校验和 39 项相关容量回归通过。用现役 Order 已升级／Trade 仍原版的真实混合镜像做只读反例，新入口按预期拒绝，未创建压测账户或启动压力流量。待新 Common 完整 P0、原集群逐台恢复和资金验收通过后，才能用新清单开测；没有新的 TPS／P99 结果。相关证据：[升级入口回归](/Users/kong/.opentradingcore/t554-retention-20261204/qualified-pressure-inventory-tests.log) · [容量回归](/Users/kong/.opentradingcore/t554-retention-20261204/qualified-pressure-capacity-tests.log) · [真实混合版本拒绝](/Users/kong/.opentradingcore/t554-retention-20261204/qualified-pressure-live-rejection.json)。

### 架构核对：轮转与恢复仍存在耦合和适用范围限制

以下结论来自当前 `fe17338` 源码核对，未据此改动恢复或回收判据，实际延迟影响仍待持续流量测量：

- 常规 WAL 轮转复用 `stageWalRotation → COOPERATIVE_SWAP`：备节点在 Home 主节点仍存活时发起下一 Epoch，双方退休旧存储、重放并签署新镜像，之后再自动归还 Home。上一 JAR 已通过的轮转场景中，P000 从原 E2 前进到 E4 后回 A。这使日志轮转承担角色切换和状态重建成本；功能门禁通过不等于其交易停顿符合 P99 目标。
- 节点仅在 `homes` 为空时考虑退役 WAL 压缩与轮转；维护扫描还要求全部分区严格 READY。因此一个分区长期等待恢复，可能延迟同一节点其他已安全恢复分区的 WAL 维护。已有分区独立恢复授权并未自动消除这处维护调度耦合；后续必须用“保持一个分区恢复，另一个分区实际压缩／回收”验证，且继续保留该分区的双物理凭据与引用水位校验。
- `strictReplicaWalBytesForRotation` 在客户端策略为异步时返回零，当前自动轮转仅适用于严格客户端策略。本机 Demo 正在运行严格策略，不能据此宣称异步策略也已长期自动限容。异步下的正常轮转必须处理仍未复制的本地确认尾部；不能直接删掉策略检查，将正常维护变成已确认交易丢失。

当前顺序是先完成本轮 Common 完整资格与原卷恢复，再测健康稳态和跨轮转窗口的成交延迟、拒单、报价间隔及数据一致性。常规分段与故障选主的职责如何分离，需要以该测量和已批准的签名检查点回收约束形成具体方案，继续按独立 Common 门禁验证。

源码定位：[维护选择及全局条件](/Users/kong/Documents/Codex/otc-simulation-release-20261126/sources/common/src/main/java/com/app/common/replication/CommonCertifiedWitnessedReturnRunner.java:318) · [轮转复用角色交换](/Users/kong/Documents/Codex/otc-simulation-release-20261126/sources/common/src/main/java/com/app/common/replication/CommonCertifiedFailoverCoordinator.java:279) · [异步策略轮转范围](/Users/kong/Documents/Codex/otc-simulation-release-20261126/sources/common/src/main/java/com/app/common/replication/CommonCertifiedNodeRuntime.java:1664)。

### 认证日志载荷移除：源码已提交，现役未部署

此前只读诊断确认 Shared 的 `LoginSvrClient` 在 INFO／DEBUG 输出完整会话 Map、sid、用户查询回包及设备字段。Shared `1db1f59` 移除这些载荷和登录名称哈希日志，仅保留静态缓存事件、查询记录数及失败异常类型；认证、缓存键、消息处理与查询返回规则保持原逻辑。JDK 8 离线编译 160 个源码及 11 个测试源码通过；这是编译检查，没有将其写作测试执行通过。源码已推送 Shared 的 `release/public-simulation-20261126`。

本轮 Common-only 镜像仍按原 Shared JAR 字节核验，未将此改动混入 Common 维护；认证日志修正须随后续应用候选构建和部署验收。现役日志不能据源码已改而声称不再包含会话信息，后续诊断继续只提取白名单字段。证据：[编译记录](/Users/kong/.opentradingcore/t554-retention-20261204/login-log-metadata-compile.log)。

### Order 分区去重快照扫描优化：独立开发，尚未部署

现役代码每次生成／安装一个分区的请求号快照，都会遍历整台节点的记录。已将分区索引作为原记录的派生引用维护，保留原全局请求身份冲突检查、签名过期处理及完全相同的快照字段；新的空分区操作不再扫描其他分区。Order `a5465e3` 的冻结完整模块编译及 11 项相关测试通过，涵盖暂存释放、跨品种身份、分区安装、历史跨分区复用、旧过期帧、并发其他分区写入与 WireFormat。后续 `3c775c5` 避免重复复制已复制的恢复行，并复用已存在的分区桶，冻结完整模块的同 11 项回归及同预算百万条容量检查也已通过。

同一导出的原生产类与已审阅类，在十万条／十分区的离线模型中，128 个空分区快照的五轮中位耗时为 2,210.39 ms／1.80 ms，空分区还原为 1,989.39 ms／3.19 ms；所有原记录保留。该差异属于局部扫描成本，不能当作整套 TPS 或 P99。原生产 Registry SHA `415872a1…`，第一版审阅／冻结 Maven 编译产物均为 `23becaf2…`，测量绑定真实 class。

首次百万条检查在验收程序生成两份巨型 JSON 字符串做最终比较时耗尽 1,280 MiB 测试堆，失败保留，现役没有执行该代码。检查改为逐条比较完整 JSON 值，保留同一字节级字段／顺序校验，并显式保持百万条注册表存活到堆采样。原版与第一版优化均在相同 1,280 MiB 堆通过百万条、23 小时不提前到期、无淘汰、两份十万条原 WireFormat 往返。活状态保留堆分别约 785,063,296／827,547,072 字节，索引成本约 42.5 MB；总脚本耗时 15.5／26.7 秒，包含数据生成、安装、两次编解码与比对，不能把局部扫描变快扩大为全流程耗时已改善。最后一版同预算通过，保持百万条活状态时保留堆为 827,545,864 字节。中间一次未正确保持工作集存活的采样无效，不用于容量结论。

补充阶段计时样本：原版／最后一版的百万条安装约 4,462／3,853 ms，数据生成约 6,757／5,671 ms，两次镜像编解码、还原及完整比对约 12,560／23,280 ms。同为 1,280 MiB 测试堆，且独立 Common 门禁同时运行，这不是安静环境下的服务压测。大镜像阶段尚无整体加速结论，仍需按实际运行堆核对 GC／镜像开销；不把扫描局部收益扩大为端到端收益。

证据：[原类与审阅类绑定](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index/registry-byte-bindings.json) · [扫描原版](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index/production-baseline-100k-scan.log) · [扫描优化](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index/partition-index-100k-scan.log) · [百万条原版](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index/retained-live-baseline-1m-1280m.log) · [百万条优化第一版](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index/retained-live-reviewed-1m-1280m.log) · [最后一版复验](/Users/kong/.opentradingcore/t554-retention-20261204/order-partition-index/final-reviewed)

### 现场自然故障与自动恢复：仍判稳定性未通过

本轮只读巡查曾出现十个 Robot 仍 RUNNING／400 笔报价，但五分钟只有八个租户成交；KSDWCI、LBY3K7 未出现在成交及资金投影窗口，检查如实为 NO-GO。Trade 存在复制控制超时、Primary 被隔离和自动严格恢复记录，P019／P186／P189／P252 等分区由 E2 前进到 E4。没有手改角色、Epoch、READY 或重启业务进程；后续两侧实际角色各 256、写角色各 128，五分钟十租户 941 笔成交，资金配对零异常。完整财务复查通过：22 余额、22 持仓、10 游标、412,623 个前驱链接一致。

原失败保留，后续恢复不追认中断窗口通过。超时的触发根因仍需分析；样本中 Mac 内存空闲比例 75%，Colima 可用约 1.7 GiB、3 GiB swap 已用满，但不能据此单独认定内存就是根因。Trade 没有 Full GC；后续一秒线程 CPU 采样未再捕获先前的单核高占用。这些是诊断观察，不能用增加超时或租约替代修复。

证据：[原业务失败](/Users/kong/.opentradingcore/t554-retention-20261204/business-drop-1055/initial-failed-observation.json) · [自动恢复后业务](/Users/kong/.opentradingcore/t554-retention-20261204/business-drop-1055/followup.json) · [完整财务复查](/Users/kong/.opentradingcore/t554-retention-20261204/business-drop-1055/financial-followup.json) · [新旧 JAR 对照](/Users/kong/.opentradingcore/t554-retention-20261204/nonempty-home-regression/comparison.json)

### Colima 同盘离线维护准备：尚未停机或修复

只读确认 Docker 和 `/var/log/journal` 同在 `/dev/vda1`，而非另一块健康数据盘。超级块仍为 `clean with errors`，错误计数 1，时间为 2026-11-29 09:42:53，函数 `ext4_journal_check_start`；最近挂载是 12 月 3 日。当前未见新的内核 I/O／ext4 错误，不能仅据历史标记认定本次复制超时由它引起，也不能把文件系统视作已完成健康验收。

原虚拟盘 `/Users/kong/.colima/_lima/colima/disk` 为 180 GiB，实际分配约 50.9 GiB；root 分区从扇区 2,099,200 起始，每扇区 512 字节。11:28 Mac 可用约 110.6 GiB，同 APFS 设备的原生 clone 能力及稀疏 extent 定位已用自建小文件／只读 seek 验证，本机 `e2fsck` 已存在。以上没有停服务、复制运行中磁盘作为恢复凭据或执行 fsck。

准备方案：待当前 Common 验证与恢复完成，先记录十租户、严格角色、水位和财务基线，正常暂停写入并停同一 Colima；核验其实际退出后，克隆原盘保留完整回退点，在克隆数据上离线只读检查。只有确认属于无引用旧记录或其他已核实元数据问题，且不会改动现存业务文件内容时才修复；遇到涉及现存文件、丢弃数据或新异常立即停止。修复须先在克隆分区通过复验，再仅将已核验变更块用于同盘恢复，原备份保持不动；回归后重新核对 Common 双副本、财务、十租户及归档。预计维护 15–30 分钟，离线检查若暴露新问题则不能承诺按时完成。不会在挂载中的盘上修复，也不会仅清除错误标记。

用户已明确选择“本轮先不停机，继续 Common 修复”。本轮维持 Colima 运行，离线维护后置，未执行停机或修盘；既有 Common 独立验证与受控逐台更新继续推进。历史文件系统错误仍列为未完成验收项，不能声称已修复。

准备证据：[只读前置检查](/Users/kong/.opentradingcore/t554-retention-20261204/filesystem-maintenance-preflight/plan-preflight.json) · [现役超级块只读记录](/Users/kong/.opentradingcore/t554-retention-20261204/filesystem-maintenance-preflight/original-live-superblock-readonly.txt)

## 第一轮退役累计提交索引与轮转预检修复（2026-12-04 历史记录）

完整候选已通过 340 项安全检查（另有三项既有外部历史跳过）、四项冷启动、四项在线 LOCAL 恢复、两项分区隔离、大历史和 24 项独立物理故障场景；最终 256 分区双向接管／再次崩溃亦于 09:34 完成；随后现场业务集成暴露顶部缺陷。冻结候选中的索引回收也已通过原字节审核，两侧各保留 1,057 字节和原双签，回收前后分别完成 1,086 次当前读取、187 次归档读取。[正式候选字节审核](/Users/kong/.opentradingcore/t554-retention-20261204/frozen-index-physical-byte-audit.json)。

Common `041f133` 修复以下两处独立问题；现场部署及后续缺陷见顶部。第一处是轮转预检把单批最多 4,096 条误当成整轮 WAL 最多 4,096 条；现役只读抽查的 Order／Trade 分区已分别达到 81,023／33,141 条，继续增长到 256 MiB 时会被错误阻止轮转。修复保留完整双签、干净物理提交水位、8 GiB 原始字节预算和原有流式分批恢复，只解除错误的总条数限制，不扩大每批内存窗口。

第二处是已退役的 V2 累计提交索引保留全部证书行。新路径先沿用原流程核验两侧退役证明、双签镜像、两个独立安装结果及两份完整 gzip WAL，再锁定本侧已关闭索引，完整验证原链，将同一最后累计证书的**原始双份 RSA 投票字节**保留为单条存储记录。只重置本地存储链前驱，不重签、不产生授权、不删除历史 WAL，不适用于旧 V1 独立序号证书。写入临时文件、落盘复验、再核对现任授权与目录／文件实体身份后原子替换；进程中断时原索引仍可读并可重试。

定向真实双节点演练通过：80 笔严格提交，A 阈值为零、B 为 2,480 字节，自主轮转后两侧原 WAL 自动回收；各侧索引从 88,431 字节缩至 1,057 字节，原双签完全相同。实际运行时在回收前后完成 1,091 次当前历史读取、356 次归档读取；随后同时杀掉两侧进程，冷启动恢复原状态，再完成 E4 的新严格双副本提交。旧版加上单独的预检修正仍按预期失败于索引未回收，原失败记录保留。五项索引安全测试通过，包含活动读写锁、尾部不完整、授权消失、目录被替换及回收中途 SIGKILL。发布证据校验器另有 18 项回归通过。

冻结候选 JAR：`2ea538d67981e1bd71606792cc1f5b19478f7b0361775138097c9ca0ff7b398e`。当时完整门禁正在执行，现已完成，部署结果见顶部。部署前十分钟十租户 RUNNING、400 笔报价、1,638 笔唯一成交，资金分录配对零异常、投影年龄一秒。此窗口检查不替代本轮新代码 HA 验收。

**仍未完成：** Trade 至少 24 小时回执保留与确定性过期拒绝、未完成／跨服务引用保护，以及 gzip 历史的最终检查点删除。本次缩减每个退役 Epoch 的索引，不代表 Epoch 数量或总历史已封顶，也不代表 1,000 TPS／客户端端到端 P99 ≤20 ms 达标。

证据：[真实双节点定向日志](/Users/kong/.opentradingcore/t554-retention-20261204/index-native-after.log) · [原字节复核](/Users/kong/.opentradingcore/t554-retention-20261204/index-native-after-byte-audit.json) · [完整资格进度](/Users/kong/.opentradingcore/t554-retention-20261204/retired-index-candidate/qualification/state.json) · [现役业务窗口](/Users/kong/.opentradingcore/t554-retention-20261204/business-during.json)。

### 十租户请求号容量检查

只读实读现役 Order A／B：配置上限均为 200,000，保留期均为 86,400,000 ms，当前分别保留 168,106／70,832 条。接管后必须容纳双方恢复的数据，不能仅按当前各自主分区估算内存／受理上限。此为维护前样本，容量配置后来已调整，见顶部。此结果暴露持续运行及接管的容量风险，不是已经发生资金差异。

从现役镜像只读导出原 classes／lib，离线使用同一 `OrderClientIdempotencyRegistry`、快照类型及 WireFormat 验证：十个分区合计 1,000,000 条、年龄 23 小时，无提前到期／淘汰；旧 200,000 上限在恢复到 300,000 条后明确拒绝，新 1,000,000 上限允许继续。每分区 100,000 条的原快照为 39,700,228 字节，压缩约 8.72 MB，两次完整解码还原保持全部请求身份与指纹。测试使用不重复的 SHA256 请求指纹及不同订单编号，未用重复字符串夸大压缩收益。最大堆 1,280 MiB、保留堆约 785 MB，进程峰值 RSS 约 1.53 GB；现役 Order 配置为堆 1,792 MiB／容器 2,816 MiB。这是指定十分区模型的离线容量检查，不能代替全业务内存、单热点分区或吞吐量验收。

容量检查源码纳入 `tests/fixtures/order-retention-capacity/OrderTenTenantRetentionCapacityCheck.java`，绑定的三个原生产类 SHA 及运行结果保留于 [离线容量证据](/Users/kong/.opentradingcore/t554-retention-20261204/order-capacity-offline/capacity-1m-1280m.log)。`mac-demo-fresh.py` 新增显式参数 `--order-idempotency-max-entries 1000000`，写入 Order A／B 的各阶段配置，避免重建时遗漏已审核容量；未指定时继续沿用模板。当前十租户本机配置应与 `--order-memory-mib 1792 2816` 一起使用，仍保留至少 24 小时和原有过期提交规则。原模拟盘的容量修正将随受控维护进行，不能把离线检查写成已部署。


## 重建后过夜实检（2026-12-04 06:48）

本轮沿用 `mac-demo-20261203-221530`，未重启进程、修改轮转阈值、清空新数据或增加定时巡检。Order／Trade 四节点、Robot、APS 和 Projection 均持续运行约八小时，容器重启计数为零、未报告 OOM。四节点实读各 256 个认证角色、128 个可写角色、零恢复占用，同一 Common 包及 256 MiB 阈值均保持。最近十分钟十租户 RUNNING、400 笔报价、2,314 笔唯一点价成交；资金分录配对零异常，22 个余额／22 个持仓、281,999 个前驱链接和十租户消费水位核账通过。该结果是最近窗口业务与当前进程实态，不代替整夜每笔请求无中断的证明。

快照归档不是仅有定时配置：已完成 52 轮，未发现失败轮次，安装脚本哈希与仓库一致。四侧合计 1,752 份 gzip 快照，占 1,139,721,856 字节；每侧抽验一份实际 gzip，读完 CRC 并重新计算 SHA256，均与原摘要一致，原 raw 快照确已移除。06:30 一轮实际压缩 40 份、释放 231,702,528 字节。现盘未满 48 小时，过期压缩快照删除计数为零，不能当作已验证保留期删除。

**WAL 轮转／回收仍待自然触发，未发生故障。** 四侧尚未出现 raw WAL 回收事件，检查到的 A 侧 256 份 WAL 仍在 E2；Order 总 raw 约 1.02 GB、最大单分区 107,429,013 字节，Trade 总 raw 约 1.71 GB、最大 180,017,097 字节，均未达到每分区 268,435,456 字节阈值。没有为了制造回收结果临时降低阈值、填充数据或更改 Epoch。现时 Mac 可用约 110 GiB、VM 可用约 133 GiB；VM 可用内存约 8 GiB，未发现内核错误级日志。

剩余容量工作不能用快照压缩替代：Trade 现行回执只有请求号、结果、指纹，尚无完整的确定性到期删除路径；Common 已压缩 WAL 和提交索引仍保留历史。最终回收必须在现有 Common 提交／快照路径内实现，持久化并重放一致的期限边界，保留未完单和跨服务引用，过期重试明确拒绝。不得按文件时间直接删除后把“找不到历史”解释为“从未提交”，否则可能重复结算。既有 24 小时合同有效，尚未启用最终删除。

证据：[业务窗口](/Users/kong/.opentradingcore/t554-overnight-20261204/business.json) · [核账](/Users/kong/.opentradingcore/t554-overnight-20261204/financial.json) · [实际认证角色](/Users/kong/.opentradingcore/t554-overnight-20261204/actual-census.json) · [压缩文件抽验](/Users/kong/.opentradingcore/t554-overnight-20261204/physical-snapshot-archive-audit.json) · [归档任务执行](/Users/kong/.opentradingcore/t554-overnight-20261204/archive-service-proof.json)。长运行后的五分钟复测已通过稳态业务检查：1,183 次报价请求、1,175 次点价请求且均有窗口内配对成交，十租户均 RUNNING；结算未完成数、待双副本确认数和超时未终态单均为零。复测核对 288,497 个前驱链接、十租户消费水位、余额和持仓均无差异。成交入 Trade 到 Order 发布结果的 P50=26.379 ms、P99=49.480 ms，仍不符合此前 20 ms 目标；本轮没有实施 1,000 TPS 压测。该测量不等于客户端端到端延迟。[完整五分钟证据](/Users/kong/.opentradingcore/mac-demo-20261203-221530/robot-steady-10-224635.json)。归档逻辑 14 项回归通过。当前新盘继续运行，未做业务代码或部署变更。

## 直接重建并启用归档（2026-12-03 22:31）

按用户“直接重新部署，启用 WAL 归档”的指令，在原 Mac／同一 Colima 替换为 `mac-demo-20261203-221530`，新 SQL、WAL、快照和受认证控制命名空间，未复用旧 Epoch 凭据。当前基础业务验收通过：Order-only 和带资金产品开户、实际成交、公共成交逐笔匹配及资金持仓投影核账均 PASS。十个 Robot 租户五分钟持续运行核验已通过：均为 RUNNING、400 笔报价、776 笔真实点价成交，资金分录配对零异常，22 个余额／22 个持仓及 3,506 个前驱链接核对无差异。成交入 Trade 到 Order 发布的样本 P50=25.114 ms、P99=39.339 ms，不是客户端端到端延迟，也不构成 1,000 TPS／P99≤20 ms 性能达标。

Order、Trade 及其见证统一为已完成独立 P0 的 Common `677c5d0`，JAR `b7b33c83a42ea47ba5920690a2c62c8a5489c7978f08ec8fe7d2daaf7854dff3`。实际四节点各核验 256 个认证角色、128 个可写角色、零恢复占用；四侧均且仅有一次 `common.strict.wal.rotationBytes=268435456`，后台归档线程使用相同 JAR。主备物理落盘、Epoch/Fencing 和 15 秒租约保留。构建只更换现役已验证业务镜像中的 Common，核验其他类与依赖文件未变；用户未提交的业务改动未被打包。

新增 `mac-demo-fresh.py --common-wal-rotation-bytes 268435456` 复用已有轮转校验，仅接受完整物理验收通过、双方包哈希一致且具备回收证明的候选；普通构建清单同步记录候选目录。新卷快照归档定时器每十分钟执行，48 小时压缩快照保留期，已完成首次执行；旧卷归档定时器已停用。Common 在退役 Epoch 安全证明满足后压缩并回收 raw WAL，**gzip WAL／提交索引的最终历史删除尚未实现，不能宣称全部历史有容量上限**。新盘尚未触及轮转和保留期，未将初次定时执行冒充实际旧 WAL 删除。

公网主站、交易、租户、平台四站 HTTP 200。行情使用既有 Mac 代理的固定 VM 地址 `192.168.5.2:10808`，没有使用临时 SSH 转发作为新盘依赖。证据：本机 `~/.opentradingcore/t554-redeploy-20261203/` 的镜像逐文件核验、四节点实态、部署日志与归档安装日志。持续运行证据：[五分钟十租户验收](/Users/kong/.opentradingcore/mac-demo-20261203-221530/robot-steady-10-142357.json)。旧模拟盘清理完成：移除 49 个停用容器、9 个旧数据卷，以及确认无运行引用的原宿主业务数据目录；仍在使用的 Web 配置等宿主绑定目录和所有新卷保留。大旧 WAL 卷删除超过客户端 180 秒等待，随后核验 Docker 后台已完成，再顺序清理余卷，没有强制重启或重复删除。最终 Mac 可用 135 GiB，VM 可用 147 GiB。清理前后新盘进程身份保持不变，最新一分钟十租户仍为 RUNNING、400 笔报价、129 笔真实成交、分录配对零异常、投影延迟 0 秒。原始结果：[最终业务复核](/Users/kong/.opentradingcore/t554-redeploy-20261203/final-live-business.json) · [旧卷清理](/Users/kong/.opentradingcore/t554-redeploy-20261203/old-simulation-data-cleanup.json) · [旧宿主数据清理](/Users/kong/.opentradingcore/t554-redeploy-20261203/old-host-data-cleanup.json)。本次没有在新盘执行额外业务 SIGKILL 演练或压力测试；不能用基础恢复与五分钟稳态通过宣称生产性能／长周期稳定性全部通过。

## 现役恢复核验（2026-12-03 21:32，未恢复业务）

当前整体 **NO-GO**。Mac 在 18:43 重启，21:23 启动原 Colima，未重建环境、删除原卷或改变 15 秒租约。现存 ZooKeeper 清单中 Order、Trade 各 256 个 READY／STRICT_QUORUM **不等于实际认证角色完整**：21:31 Trade A 实际角色 250／256、可写 126／128；B 249／256，可写 123／124。P071、P082、P163、P171、P177、P189、P192 等仍受恢复或 poison 隔离。实际返回的阻塞包括 P189 镜像目标签名缺失、P082 恢复回执不安全；尚未证明缺失文件的原因，不可绕过检查或手写恢复凭据。

行情连接修复 `78dfe5d` 已提交：复用现有健康线程恢复静默断流，关闭失败连接，拒绝旧连接迟到消息，订阅去重。36 项测试及原 Common／实际 SDK 兼容复测通过；原 APS 应用其他字节不变，镜像 `sha256:6d39e4696dd9d7e544e12a44e3ca711b3e44f5b1c62ce37b2d91f6ecc53d982c`。发现 VM `/etc/resolv.conf` 指向缺失的运行目录文件，且直接出网失败；21:24 经现有 Mac 代理的独立 SSH 本地转发接通，APS 使用既有 HTTPS proxy 属性。21:26 四品种 book／depth 均有新消息，但十租户查询持仓仍报错、零报价和零成交。此网络路径尚未完成开机恢复与持续运行验证。

Common 候选 `677c5d0`／JAR `b7b33c83a42ea47ba5920690a2c62c8a5489c7978f08ec8fe7d2daaf7854dff3` 在 14:50 完成全套独立资格，包含 335 项安全检查、完整物理故障、连续多轮 raw 回收及冷启动。资格封印已复核，业务集成和性能仍未验收；现场仍为旧混合版本。此前完整门禁因源码目录未传入末段物理脚本而失败，证据保留；验证器现显式传递并提前校验目录。

用户确定的 Trade 去重合同：至少保留 24 小时，未完成订单和跨服务仍引用的记录继续保留，过期重试明确拒绝；账本和成交历史保留。该规则**尚未实现或启用删除**。现有定时器恢复，但 gzip WAL 和提交索引历史仍不能宣称有总容量上限。

证据位于本机 `~/.opentradingcore/t554-wal-reclaim-20261203/`：`successive-reclaim-source-pinned-candidate/qualification/state.json`、`price-book-recovery-release-v2/`、`network-recovery/`。后续必须先解决 Trade 原卷恢复证明缺口，再复核实际角色、十租户报价成交及资金投影；不能以容器 UP、清单 READY 或 P0 通过代替业务恢复。

## 现役维护最新结果（2026-12-03 12:40）

第一轮 `e7ad50e` 完整资格通过 335 项执行安全检查、两项分区隔离、四项在线 LOCAL 故障检查、96 MiB 堆内大历史恢复、历史前缀和普通冷启动，但“恢复中再次冷启动”未观察到预期中断：故障注入晚于全部保留主分区的恢复。该轮原样保留 NO-GO，未上线。一次提前挂起全部保留分区的复验又阻塞了旧版全局清单所需的首笔 LOCAL ACK，亦保留失败；未改变生产证明或延长超时。

测试提交 `677c5d01706456c0bbbefd32cde9ac25e227e259` 只延迟 P128 尚未成功的 Stage CAS；首笔真实 LOCAL ACK 后，由原协调器发布 P128 的 Stage，再挂起其业务重放并真实冷启动。钩子只能拒绝 CAS 或调用原客户端，不能签名、发布 READY 或返回伪造成功。定向复验零跳过通过，原始观察为 242 个 LOCAL READY、P128 E3 RECOVERING，重启后已确认指令保留并继续写入。故障时的清单、分区名及失败现场现均保存。新冻结 JAR 仍精确为 `b7b33c83a42ea47ba5920690a2c62c8a5489c7978f08ec8fe7d2daaf7854dff3`；12:36 已在新目录开始完整资格，冷启动组提前执行，其他门禁全部保留。[前轮 NO-GO](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/successive-reclaim-candidate/qualification/state.json) · [冷启动故障实态](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/cold-retained-admission-v2-focused-proof.json) · [本轮完整资格](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/successive-reclaim-fixture-v2-candidate/qualification/state.json)

按用户此前清理旧模拟盘数据的授权，已逐项移除 24 个 11 月 26／28／29 日的旧命名卷；删除前再次核对创建时间和所有容器引用，Docker 删除不使用强制参数。当前原卷及全部运行进程身份未变，VM 可用约 79 GiB。另执行一次低优先级空闲块 discard，未删除文件或改动定时器；Mac 实测可用约 37 GiB。工具报告的 68.5 GiB 是处理的空闲块范围，不当作此次新增释放量。12:25 后无新的 VM 内核警告。[旧卷核验与清理](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/old-unused-volume-cleanup.json) · [实际宿主空间及进程身份](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/host-free-block-trim.json)

连续多轮回收缺口已在独立 Common 复现并定向修复：E2 两侧 raw 回收成功后，真实后台继续轮转至 E6；E4 一侧回收 raw 后，旧代码核验更早历史时重复打开该文件，出现 `NoSuchFileException`，另一侧回收及旧序号读取停滞。原失败日志和物理现场保留。新代码复用该轮原双提交索引、退役签名、双侧安装记录和双签镜像作为原有检查点，同时递归保留消费者仍需要的更早已认证谱系，不重开已回收 raw、不跳过旧坐标，不增加证明或更改 ACK／Fencing。新用例已完成 E2／E4 双侧回收、原 Registry 的旧序号读取、两节点冷启动和 E6 新严格双副本写入，零跳过；回读物理格式及篡改检查通过。源码 `e7ad50ecb673c6cfb53ca971496e32c91cd83a3b` 已推送；此定向成功不能代替完整 P0，也尚未部署。[修复前失败](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/successive-reclaim-before.log) · [修复后真实进程](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/successive-reclaim-after.log) · [物理回读](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/successive-reclaim-focused-proof.json)

11:31，前一版 `f657760` 的资格检查为优先复现上述已见于现役后台的边界而主动中止，保留为 NO-GO；此前已完成的独立检查不充当完整资格。11:40 起 `e7ad50e` 的首轮完整资格及其后冷启动失败均见本节顶部，现役业务进程未更换。另有 22 项定向检查发现／19 项执行／3 项可选历史外部跳过、零失败；主快照归档 14 项检查通过。[主动停止说明](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/retained-window-candidate/qualification/operator-stop-reason.json)

11:35，十租户仍有 400 笔 Robot 报价，五分钟 599 个唯一点价成交，过账配对无差异，投影延迟为 0 秒。11:31 主快照归档处理 20 份镜像，释放 342,888,448 字节。原 VM 文件系统已启用在线 `discard`，另有每周空闲块回收；本次只读核对与 dry-run 不改挂载、定时器或文件。Mac 最新约 35 GiB 可用，不能将 VM 内空闲容量当作 Mac 同等可用容量。[本轮持续业务](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/readonly-status-1135-business.json)

扩大日志回读窗口后，现役两侧确实已有原 WAL 自动回收事件：A 为 P139／P140／P187／P228，B 为 P011／P065／P066。这不等于每个分区两侧均回收完成。抽查 P011 E16（1,334 条）和 P139 E13（302 条），两侧 gzip 原件的解压 SHA-256、全部帧序号及 CRC 一致，分别有一侧 raw 已回收、另一侧尚存。现任主节点经实际 Common Registry 仍能读取原头序号，返回正确原 Epoch 和当前 Epoch；未执行重启、删除或业务 apply。两侧仅用 gzip 冷重放的现场验收、Trade 接入以及全部历史容量上限仍未完成。[实际回收日志](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/readonly-status-1113/retained-raw-events.json) · [两侧压缩件与帧核对](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/readonly-status-1113/archive-pairs/proof.json) · [现役原坐标读取](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/readonly-status-1113/archived-coordinate-read/proof.json)

`f657760`／`b6541c2…` 的同配置完整首轮诊断完成，接管 91,992 ms、首次 Home 327,137 ms、256 分区物理文件一致；这不是完整资格或生产性能通过。11:23 开始的完整资格已按上文在新问题复现前主动中止并保留 NO-GO，未更改现役服务。[原完整资格记录](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/retained-window-candidate/qualification/state.json)

11:12 只读核验：Order／Trade 各 256 严格 Home，四个实际运行时各有 256 正确角色、128 写角色、零恢复占用。原十租户 Robot 继续运行；最近五分钟 971 个唯一点价成交，费用／盈亏过账配对无差异，投影延迟约 2 秒。完整财务游标检查通过：50 余额、50 持仓、10 水位及 1,016,739 个前驱链接无差异。11:11 的定时快照归档完成 20 份镜像，释放 391,618,560 字节；Mac／Colima 分别约 36／75 GiB 可用，09:00 后无新的内核警告。四个业务节点最近三十分钟均未记录原 WAL 回收事件，不能将快照压缩当作现场 WAL 回收验收。[实际角色与归档观察](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/readonly-status-1113/proof.json)

用户已明确 Trade 业务回执保留合同：至少 24 小时；未完成订单及跨服务仍引用的记录继续保留，过期重试明确拒绝。资金账本和客户成交历史不随回执回收删除。该决定尚未实现为现役 TTL；必须先持久化可重放的时间／引用边界，并证明删除回执后旧请求不会被当作新交易。禁止按照文件年龄、节点总数或当前墙钟直接淘汰。

Order A 已使用 `dc93f12…` 在原卷恢复全部 256 严格 Home，两侧各 256 实际角色／128 写角色／零恢复占用；512 组退役 LOCAL WAL／恢复镜像哈希一致，50 余额、50 持仓、10 财务游标及 986,553 个前驱链接核对通过。但原 100 秒连续性门禁真实失败，后续 B 与 Trade 更新已停止，原失败保留 NO-GO。不能将本轮描述为整套 Common 更新完成。[原维护记录](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/current-image-maintenance/execution/state.json)

完整回读表明中断发生在原 B 接管时，早于新 A 启动：FQT2D9／L7N9MX 报价间隔约 175／177 秒，IOC／成交约 187／188 秒；UT3AQA 报价约 207 秒、IOC／成交约 217 秒。对应 P228／P250 仅按默认哈希推算，不能作为分区授权证据。其余记录及原始业务日志摘要保留，不能以恢复后的账本一致性消除可用性失败。[逐租户时间线](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/current-image-maintenance/first-order-return-continuity-forensics/proof.json)

当前 Order A、Order 见证为 `dc93f12…`，Order B 仍为 `bfe6982…`，Trade A／B／见证仍为 `525deba…`；业务恢复运行，尚未全套统一。后续先独立修复接管冷任务等待。已测同一 15 秒租约、256 分区的基线：接管 110,679 ms、首次 Home 322,420 ms。读取缓冲候选 `b347dd4`／`4f4d720…` 消除了观察到的慢小读取，但接管 112,588 ms、Home 324,587 ms，未明显改善时限。合并线程本地推进唤醒 `8450552` 为 102,725／324,374 ms；补充物理退役推进唤醒 `967ecfe` 为 105,440／385,473 ms，两轮均完成全部 256 Home／相同物理存储，但未解决时限，不因此恢复现役更新。`f657760` 让 retained owner 也复用既有恢复提前受理窗口，在独立物理检查之间交替受理；不增线程、证明、RPC、配置或租约，13 项定向检查零失败／零跳过，当前仅作离线完整分区诊断，尚无完整资格。[基线](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/cold-control-two-worker-profile/state.json) · [仅缓冲对照](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/cold-control-buffered-profile/state.json) · [推进唤醒](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/cold-control-progress-profile/state.json) · [物理退役唤醒](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/cold-control-physical-progress-profile/state.json) · [既有名额复用诊断](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/cold-control-retained-window-profile/state.json)

## 持续运行巡检与 WAL 回收修复（2026-12-03 07:28，进行中）

07:02 的十分钟观察中，十租户 Robot 全部 RUNNING／400 报价，1,294 条最终点价成交报告，费用与盈亏过账无配对差异；四个投票者及原 Robot 无重启、无 OOM。07:06 两服务各 256 严格 Home，A/B 各 128 主分区；50 个余额、50 个持仓、10 个财务消费水位及 879,942 个前驱链接核对通过。[现役业务与归档日志](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/live-and-archive-0702.json) · [严格分区与核账](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/strict-financial-0706.json)

06:51 的定时快照归档成功处理 21 份快照、释放 428,421,120 字节。07:25 Colima 约 84 GiB 可用。两次只读目录盘点相隔约 22 分钟：原始 WAL 约 15.74 GiB、提交索引约 6.25 GiB、主快照目录约 11.29 GiB、恢复交换目录约 15.46 GiB；对应短窗口增长约为 633、256、807、0 MiB／小时。目录包含历史和元数据，此测量不等于稳定长期增长率，也不授权删除。[第二次磁盘盘点](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/storage-inventory-0719.json)

已复现一个具体的回收接线缺口：`common.strict.wal.rotationBytes=0` 同时停掉了旧严格 WAL 的原件压缩回收。原 Mac 只有 Order B 开启 256 MiB 轮转，因此其他节点不准备自己的压缩副本，不能完成双方校验后的原件回收。旧代码在独立进程新用例中按预期失败：A 的旧 WAL 原件没有自动回收。Common 提交 `e9c9e860511dc89515f5c22e42fdd18dea157bfc` 仅解除这个调度耦合；零阈值继续禁止发起新轮转，现有双物理检查点、两侧 gzip 完整性、原文件锁和现任角色校验保持原样。

修复后的两项独立物理用例均通过：双侧非零阈值，以及 A 为零／仅 B 非零，均完成两侧原件自动回收、完整压缩历史读取、双节点冷启动重放和新严格双副本确认。第一次补充验收因两个用例共用取证目录而报错，已保留原失败并分离目录；正式两项复验零失败／零错误。证据校验器同时要求保存真实的 A=0、B=31 配置，新增格式与防篡改检查通过。[正式定向物理证明](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/focused-reclaim-proof.json)

冻结 JAR 为 `dc93f12f2e0d47fa318f5dd5db68b550df1f3c71435c139e80059c0f0f7c7dd7`。与现役 Trade 的已合格 `525deba…` 逐项对比，仅冷任务调度类 `CommonCertifiedWitnessedReturnRunner.class` 改变，其余 815 个 class 完全相同，没有新增或删除条目。**尚未部署，不能以定向通过代替完整 P0 或现场回收通过**。[精确字节差异](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/common-archive-scheduling-byte-diff.json)

07:50，首次完整验收已通过 335 项安全、四项单节点恢复、四项冷启动等前置检查，但物理用例 `signedRecoveringPartitionCannotBlockAnotherPhysicalTakeoverAndReturn` 未完成。原日志确认，缓存检查工具新建的读取器绕开了所属运行时的分区互斥，与后台归档读取同一个原 WAL，触发 JVM `OverlappingFileLockException`。该轮保留为 NO-GO，未上线、未更改任何业务进程。[原始失败及现场](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/native-failure-observation.json)

测试提交 `221ea71` 让该工具使用原运行时已有的分区锁，并对原件已回收的情况检查实际 gzip 表示的完整性；缓存命中、破坏数据必须拒绝及替换 writer 后失效的原断言保留。另用真正的运行时读取器持续查询，要求回收前后成功读取同一个已认证的原 Epoch／序号／负载；没有跳过失败用例或延长恢复时限。三项正式定向复验全部通过：两种配置分别记录 1,065／1,070 次当前读取、184／187 次历史读取，且两侧冷启动和新严格确认通过。新冻结 JAR 仍为同一个 `dc93f12…`，正在全新目录重跑全部资格检查。[三项复验](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/fixture-v2-focused-proof.json) · [本轮完整进度](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/independent-compaction-fixture-v2-candidate/qualification/state.json)

根提交 `5dc8f7b90e4816b49b73049f7c941b9825bdf8aa` 的 [双架构候选 46975392962](https://github.com/bliplink/dc-quant-deploy/actions/runs/46975392962) 已全部成功，包括 Linux AMD64／ARM64 空机安装与浏览器业务验收。该批包含 Trade `0b9546f` 启动配置修复，Common 仍为 `920d460`／`525deba…`，不包含上段的新 WAL 调度修复。

这次原件回收修复保留完整 gzip 历史及原提交索引；**全部历史 WAL 和索引到期清理仍未接通，长期容量有界仍为 NO-GO**。旧提交索引当前支持按原序号核验证书，不能只保留最后一条就删除中间证明。后续需要按已批准的双侧检查点与真实消费者／待处理引用边界，逐项解除历史依赖，不能用目录年龄或 SQL 看起来追平代替这些条件。

08:30 的十分钟只读业务检查中，十租户全部继续成交，共 2,602 个唯一点价成交编号；费用／盈亏过账配对无差异，投影延迟约 1 秒。08:21 自动归档处理 20 份快照、释放 441,909,248 字节，下一轮按时启动。Colima 约 82 GiB 可用，Mac 约 48 GiB 可用；05:00 后未发现新的内核错误／警告。主站、交易、租户及平台四个公网入口均返回 HTTP 200，这只是可达性检查，不替代登录与交易验收。[现场观察](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/live-and-archive-0833.json)

实际安装的快照归档脚本与仓库 SHA-256 一致。原定时器保持十分钟周期、48 小时压缩件保留，CPU 35%、读取 20 MB/s、写入 8 MB/s；现役数据约 33 小时，本轮尚无满 48 小时的到期件，不能声称已经观察到这一代真实过期删除。[资源及定时器配置](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/archive-configuration-0836.json) · [安装源码一致性](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/archive-installed-source.json)

08:36 仅检查 Trade 当前主快照的文件大小及 gzip 尾部容量，最大约 31.5 MiB，低于当前 128 MiB 解码上限；没有读取业务正文或改写文件。此值不是恢复认证，未来增长仍受成交去重历史保留影响，不能把当前容量余量解释成长期容量有界。[快照容量观察](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/current-trade-snapshot-capacity.json)

08:42 补做严格分区与完整财务游标检查：两服务均为 256 严格 Home，四业务进程及两见证重启数、OOM 均为零；50 余额、50 持仓、10 消费水位及 944,662 个前驱链接无差异。08:53 对全部 256 个实际 Order 主分区读取重放后的待处理索引，十租户未结算撮合及待最终复制均为零。现场 `common-release.env` 尚是旧统一版本，原通用积压命令因版本保护拒绝运行；本次只读观察显式绑定已捕获的原 Order 镜像和已独立合格的 `bfe6982…` Common，并沿用原审计函数，没有更改部署记录或恢复权限。统一升级并核验后再同步原部署记录。[严格分区与完整核账](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/strict-financial-0842.json) · [全分区待处理索引](/Users/kong/.opentradingcore/mac-demo-20261201-232636/settlement-observation-original-20261203-085257/proof.json)

行情稳定性另有待处理项：08:58 开始的 60 秒只读采样中，活跃主节点的部分价格缓存超过现有 5 秒新鲜度；未订阅租户的备侧空缓存不当作故障。对应十五分钟 APS 原始事件检查中，BTC／ETH 各有一次约 27 秒消息缺口，正常接收延迟中位数约 250 毫秒；SOL／UNI 另有延迟到达的上游事件。此证据指向外部行情链路，尚不能细分网络与回调消费原因；不能把当次全租户成交、零积压描述为行情可用性已完全过关。新鲜度及资金规则未放宽。[价格缓存采样](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/price-cache-085833/observation.json) · [上游事件与接收时间](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/upstream-mark-price-timing.json)

09:43，全新目录的 Common 完整资格检查通过，精确冻结 JAR 仍为 `dc93f12…`、Common 源码 `221ea716db065b012442501749b4a3e7a40ce511`。338 项发现／335 项执行／3 项可选历史外部跳过；22 项独立物理用例、256 分区双向强杀和自动 Home、第三次强杀及再次 Home、只读加入被二次中断均通过；256 对 WAL 与恢复镜像一致。真实运行时读取器在两侧原件回收前后保持历史可读，两侧随后冷启动并新获严格双副本确认。首次失败批次仍保留 NO-GO，新批次未删改失败原件、未放宽门禁。[完整资格结果](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/independent-compaction-fixture-v2-candidate/qualification/state.json) · [物理封印](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/independent-compaction-fixture-v2-physical/verification.seal.json)

本轮全分区基准中，A 故障后全组接管／Home 用时约 112.7／316.0 秒，B 约 144.4／313.9 秒。这是整组 256 分区完成时间，且尚为分钟级；不能将它描述成高可用时延目标已过关，也不能当成单笔成交延迟。

已用现役原镜像分别构建仅替换 Common 的 Order／Trade 候选，逐类及非 Common 依赖字节一致。只读预检查通过后于 09:46 开始原卷受控更新，按“见证、A、B、A 启用轮转”逐项执行；每项保持真实 Common 自动接管／追平、15 秒租约、512 个物理文件对比、严格 Home、完整核账及原十租户 100 秒连续性门禁。**本轮已在 Order A 恢复后的连续性门禁失败处停止，详见本文顶部；P0 和镜像构建通过不代表现役更新完成。** [现役更新状态](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/current-image-maintenance/execution/state.json)

行情代码已补齐现役 1 秒标记价格流，新订阅／重复订阅／重连及真实定时检测测试通过；新增测试先在旧 3 秒源码按预期失败。价格服务全部 32 项通过，且同一 32 项在冻结的新 Common JAR 位于类路径首位时再次通过。源码已推送 `8805483`／`3990bed`。09:27 正常停启原 APS，同一容器、镜像、挂载及原 Robot 保持，实际既有检测器核验为 4 秒空闲／1 秒检查，未放宽下游 5 秒价格新鲜度。维护后的一分钟十租户均报价／成交，过账配对无差异；短采样仍有少量约 6 秒过期窗口，行情稳定性仍待继续收口。另已核对 APS 的旧 Common 消息缓存与候选不一致，而 MD 的相应缓存字节已一致；本轮未在生产叠加临时替代队列。[参数维护](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/price-reconnect-maintenance/execution.json) · [维护后业务](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/price-reconnect-maintenance/business-one-minute.json) · [维护后缓存采样](/Users/kong/.opentradingcore/t554-wal-reclaim-20261203/price-cache-after-093031/observation.json)

## 原卷维护结束时状态（2026-12-03 05:30）

**本次原卷恢复已完成，十租户自动报价、点价已恢复；生产容量与性能验收仍为 NO-GO。** 用户明确批准 Trade A、B 和见证共同短停后，04:36 开始维护。在同一维护窗口内修复冷启动配置覆盖问题，05:01 完成最终版本冷重放，逐户核账后于 05:05:15 恢复原 Robot。没有清空账户、持仓、历史、原卷或 RSA，没有手写 READY、物理 ACK 或恢复证明，租约仍为 15 秒。

| 项目 | 已核实状态 |
| --- | --- |
| 原 Mac 十租户 | `G89JFS/A3W2CG/B08ST8/FQT2D9/I7VFPX/L7N9MX/NXSNJE/P19RNS/PPQ9GI/UT3AQA` 均 RUNNING。原 Robot 进程、镜像保留，恢复后没有重启 |
| Trade A／B／见证 | 已更新至现场镜像 `sha256:6590a4b21e3727a7cef69d7bddb77b6a31dc8e77d6bc959e528ebf59ab32b1a3`，Trade 源码 `0b9546f`，Common JAR `525deba3002c82a152fb78dbfa92fd0b5af5b73e69dc62826e984def390f913c` |
| Order A／B／见证 | 本次未更换，保留此前 Common `bfe6982c679922e92e150614518b1741dd99338d4e196dd945cedad5bbef97d6`。当前按服务混合版本，不能描述为整套集群已统一新 Common |
| 实际双副本状态 | Order、Trade 各 256 个严格 READY 分区，A/B 各 128 Home 主分区；四个进程各核验 256 个认证角色、128 个可写角色、零恢复占用。原数据冷启动后没有 OOM 或进程重启 |
| 原数据与去重 | 两侧完整恢复 1,020,844 条回执、509,613 条终态记录；逐租户指纹与原认证历史一致，已超过旧 100 万 FIFO 上限而无跨租户淘汰 |
| 业务核账 | 原十租户全部已提交余额、冻结、持仓、订单与配置逐实体零缺失、零差异。额外配置只允许与原 SQL 完全一致的启动默认值。公网验收后 50 个余额、50 个持仓与认证投影一致；10 个消费水位追平、836,307 个前驱链接无差异 |
| 公网真实交互 | `G89JFS` 新测试账户完成 BTCUSDT 多开／多平／空开／空平各 0.01；成交历史实时可见、费用／盈亏与双边成交配对、提现 1 的重复请求不重复扣款、限价撤单、两单全撤及八种条件／跟踪委托撤单均通过。本次遗留的另一测试账户 0.01 多仓已按页面平掉 |
| 自动快照归档 | 原每十分钟定时器继续运行。05:21 成功处理 19 份旧快照，释放 369,672,192 字节，两个服务均可处理全部 256 分区；Colima 约 89 GiB 可用、Mac 约 60 GiB 可用 |
| WAL 与长期容量 | 独立 Common 已通过轮转、原始冗余件回收、故障与冷重放门禁；本次 Trade 保留原轮转配置，未额外开启参数。现场活跃 WAL 回收尚未完成验收，全部压缩历史 WAL／累计提交索引的容量上限仍未完成，不能保证长期磁盘不增长 |
| 性能 | 五分钟自然流量 476 次点价全部配对最终成交，服务间点价入口至最终成交 P99 为 72.253 ms。非客户端端到端、非压力测试；1,000 笔／秒且端到端 P99≤20 ms 目标未通过 |
| 发布候选 | 根提交 `b6702a7` 的 [双架构候选 46929263161](https://github.com/bliplink/dc-quant-deploy/actions/runs/46929263161) 已全部成功，包含 Common `920d460`／Trade `fc14867`。不包含本次 `0b9546f` 的启动配置修复，不能把上一轮全绿当作新版本已通过 |

### 本次修复、验收与边界

冷重放实际发现：`DataFacade` 在 Common 恢复后加载 SQL 默认设置，会覆盖两条已经提交的 UT3AQA 杠杆设置。原镜像新增回归测试两项均失败。`0b9546fd679958739784203e3fb93eb0f48347c7` 改为启动默认值只补缺失键；已恢复的设置优先，正常业务修改仍走原提交路径。不增加恢复流程或业务专用 Common 分支。冻结该提交、排除工作区无关改单变更后，65 个测试类、290 项测试全部通过。

最终镜像仅在先前去重候选基础上再更换 `DataFacade` 的两个 class，Common 字节不变。实际 ARM64 镜像的配置回归、96 MiB 堆内 105 万回执及 105 万终态容量检查、512 MiB 堆内十租户正序／逆序共同恢复全部通过。[精确镜像及验证输入](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-settings-bootstrap-image-0b9546f-common525/image.json)

审计工具初版把 JSON 小数转为浮点，曾错误报告持仓量哈希差异。核对实际十进制字段后没有数量差异；工具已使用 BigDecimal、保留早期失败证据。只对既有快照中的行情派生风险字段作相同归一化，不忽略资金、冻结、持仓量或已提交配置。[最终原数据比对](/Users/kong/.opentradingcore/mac-demo-20261201-232636/trade-receipt-maintenance-plan-20261203/settings-followup/execution/final-business/proof.json)

05:06 起五分钟连续观察：484 次报价、476 次点价、476 次最终成交，无未配对请求；四个投票者和原 Robot 无重启，两个服务保持全部严格双副本。延迟 P50／P95／P99／P99.9 为 29.554／52.397／72.253／122.098 ms，最大点价间隔约 10.12 秒。后续十分钟只读核对，十租户仍均有最终成交，费用与盈亏过账零配对差异。[连续运行证据](/Users/kong/.opentradingcore/mac-demo-20261201-232636/trade-receipt-maintenance-plan-20261203/settings-followup/execution/robot-steady-5min.json)

公网验收最初暴露两项独立问题：Demo 注册配额已用满，以及测试脚本刷新后落在无报价旧测试品种 BTC003USDT、却继续按 BTCUSDT 验证。已通过受认证平台 `UPDATE_TENANT` 接口将原十租户用户配额提升至 100，保留配置版本和操作审计；新 Demo 创建默认配额同步为 100。脚本在每次 0.01 交易前选择并核对 BTCUSDT，修正后完整验收通过。这没有修改交易页面；刷新后品种选择行为仍是后续易用性改进项。[最终公网验收](/Users/kong/.opentradingcore/mac-demo-20261201-232636/trade-receipt-maintenance-plan-20261203/settings-followup/execution/public-001-G89JFS-final/funded-maker-acceptance.json)

独立 Common 的双向故障门禁已通过，本次现场验证是原数据共同冷启动、严格双副本恢复与持续业务；没有再强杀现役交易进程。新版本在原十租户业务上的双向热切换、性能目标以及完整历史容量有界仍须分别验收。维护结束后让原系统持续运行，不追加未经必要性证明的重启或故障注入。此前维护前记录和失败证据保留如下，以本节为当前状态。

## 维护前记录（2026-12-03 01:14，已由上述实际执行与验收更新）

| 项目 | 已核实状态 |
| --- | --- |
| 原 Mac 十租户 | 经用户明确授权，22:08:51 正常暂停 RobotSvr，退出 143、非 OOM，账户与 Order／Trade 原卷保留。23:26 十租户 Robot 元数据均 STOPPED、报告挂单数零；元数据不替代 Order 挂单及资金冻结核账。修复验收前不恢复自动报价 |
| 四个 Order／Trade 投票者 | Order A／B 和 Trade A 使用此前已验证的 Common `bfe6982…`；Trade B 仍为 `cd85cd9…`。最后检查两服务均 256 严格 Home。新 Common 和 Trade 去重修复尚未部署 |
| 公网交互 | 此前 0.01 双向开平、手续费／盈亏／提现幂等、撤单及十租户 PC／手机 K 线通过；不代表暂停 Robot 后仍有自动做市流动性 |
| 自动主快照归档 | 已启用；00:50 批次成功，释放 9,654,272 字节，Trade 256 分区均可处理。00:50 后 Colima 约 91 GiB 可用，Mac 最近采样约 62 GiB |
| 自动 WAL 轮转与冗余原件回收 | 新候选 23:09 完整 P0 通过；原 Order B 开启 256 MiB 参数，截至 22 点观察未记录原件回收事件。Trade 集成及现场回收验收未完成 |
| 全部历史 WAL 容量上限 | 尚未完成；压缩原始副本不代表全部 gzip 历史与累计提交索引均可到期删除 |
| Trade 业务去重隔离 | 暂停后 A／B 约 971,938／972,198 条。完整认证历史重放证明，当前内存差异可由备用侧尚未 apply 的尾段解释，不能直接判为丢失。全量恢复需 1,020,844 条回执，旧节点接管会触及 100 万 FIFO 上限。修复已提交，尚未部署 |
| 性能目标 | 持续 1,000 笔／秒、端到端 P99≤20 ms 尚未通过。此前原卷 Trade 滚动点价／成交最大间隔约 117 秒，超过 100 秒门槛，仍为 NO-GO |
| GitHub 新候选 | 新根提交 `b6702a7` 的运行 46929263161 正在检查交易核心，其他构建及双架构基础设施隔离已通过。旧根 `4fe64ac` 的运行 46887773462 在 Common 21 项物理用例中有 1 项失败：整节点退出后，存活侧未在测试固定的 45 秒内继续写入；未执行到 Trade 隔离门禁。原子进程现场未随旧产物收集，深层原因仍未确认，不能将旧批全绿或本机通过替代本批结果 |

新 Common 提交 `920d4607063cca6344041aa5972966e2ae54a617`（生产改动 `f2b0725`，后两提交修正物理回收测试的观测时序），精确 JAR 为 `525deba3002c82a152fb78dbfa92fd0b5af5b73e69dc62826e984def390f913c`。新候选在 23:09 完成完整资格检查：338 项发现、335 项执行、3 项可选历史外部用例跳过、零失败；21 项独立物理进程门禁、双向 256 分区崩溃接管、自动回主、第三次崩溃、只读加入被二次中断、两侧 WAL／镜像一致、原件压缩回收后的冷重放全部通过。资格封印重新核验通过，`production_go=false` 保留业务与性能门槛。[精确资格状态](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/witness-wakeup-fixture-v3-candidate/qualification/state.json)

该候选只在现有见证冷任务执行器合并响应 Stage 变更，保留 250 ms 轮询回退、原 RSA／物理 ACK／Epoch／Fencing／15 秒租约。P0 两次全分区接管约 110 秒和 138 秒，回主约 323 秒和 304 秒，依然偏慢。这不是端到端交易压测结果。

Trade 修复提交 `fc14867a5386242675ce1d079b3608d2a8328b0c`，取消节点总数驱动的跨租户 FIFO 淘汰，使用现有 RocksDB 依赖将超出内存预算的精确回执、请求指纹和终态保护保存到新建的私有可丢弃索引。必要性是保留完整去重历史而避免再次耗尽 Java 堆。该索引不提供独立持久化或恢复证明：关闭后删除，崩溃后不重新打开；仍仅由原 Common 快照／认证 WAL 的业务 apply 重建，不引入 ACK、租约或第二套恢复流程。全部记录不设置新 TTL，不能将其描述为历史磁盘容量已经有界。

冻结该精确提交、排除工作区中无关改单变更后，64 个测试类、288 项测试全部通过；原有跨租户乱序隔离门禁不改判据并通过。新增 105 万条成交回执与 105 万条终态记录容量检查在 `-Xmx96m` 下通过（实际最大堆 89,653,248 字节），最老结果及终态保护保留，流式遍历完整，正常关闭后私有索引目录清空。检查绑定实际去重类和全部索引内部类的 SHA-256；这不是交易吞吐量或 HA 验收。[隔离与容量证据](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-isolation-and-capacity-fc14867/proof.json)

原数据验证中，`G89JFS/P192` 通过现有 `readCertifiedCommittedWindow` 读取 E2 至当前 E8 共 86,128 条原坐标已认证记录、477,857,145 字节，当前 E8 水位 8,069 在首尾保持一致。随后十租户全部完成原始空基线、认证坐标、去重指纹／终态保护及资金持仓等业务实体的全历史重放，与原双侧一致镜像加尾段逐一比对通过，共 829,238 条认证记录、84,070 条现役镜像尾段。持仓的行情派生风险字段仅采用既有快照捕获相同的归一化，不忽略余额、冻结、持仓数量或指纹。只读导出不修改现役状态、不授予恢复权限。禁止直接合并两侧内存集合、放宽快照哈希或把未认证 LOCAL 尾部当作提交历史。

十租户原镜像和认证尾段还共同恢复到同一个新去重实例，正序与逆序恢复各一次；每户均与独立完整历史的回执／结果／指纹／终态哈希相同，全部 1,020,844 条回执和 509,613 条终态记录保留。现有原认证数据可按原镜像与 WAL 重建，无须合并两侧内存或新增恢复证明。[十租户独立比对](/Users/kong/.opentradingcore/mac-demo-20261201-232636/certified-history-nine-dmivy6gh/ten-tenant-offline-summary.json) · [共同恢复与逆序验证](/Users/kong/.opentradingcore/mac-demo-20261201-232636/certified-history-nine-dmivy6gh/shared-index-fc14867/proof.json)

候选现场镜像 `sha256:93240a6fe863fd2b39fdd485fd1fa3ed3d7863611f8109b050a12512a6792384` 保留原 Trade A 镜像的启动环境、共享库及其他业务字节，仅替换 7 个去重实现 class 和精确 Common JAR `525deba…`。逐文件核对通过；原 RocksDB JNI 9.1.1 与冻结测试依赖相同。在原 Mac ARM64 容器内使用此镜像再验 105 万条回执及 105 万条终态记录、96 MiB 堆上限，通过；这不是交易性能或现场 HA 验收。[镜像字节清单](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-receipt-index-image-fc14867-common525/image.json)

同一 ARM64 镜像还在 512 MiB Java 堆内完成十租户原数据共用实例的正序、逆序恢复，所有 1,020,844 条回执及 509,613 条终态记录与原认证历史相同。维护输入共 66 份文件已绑定 SHA-256，包括原镜像、认证导出、逐户比对、共同恢复与实际镜像检查；只读执行前检查通过，未停 Trade 或见证。[镜像内原数据验证](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-receipt-index-image-fc14867-common525/native-ten-tenant.json) · [冻结验证输入](/Users/kong/.opentradingcore/mac-demo-20261201-232636/trade-receipt-maintenance-plan-20261203/validation-bundle.json)

CI 诊断补充仅收集既有独立故障测试的子进程日志、最终清单及进程事件，不导出 WAL、镜像或身份文件；最多 64 MiB，经原加密上传流程交付。已用完整 P0 现场验证收集 117 份诊断日志，约 10.8 MB。此改动不延长 45 秒测试时限或 15 秒生产租约，也不改变恢复判据。新增容量检查失败时同样保存编译与运行日志。

不能直接用旧版逐台接管部署：完整接管所需记录已超过旧节点 FIFO 上限。已准备原 Trade A／B 与见证的受控短停更新方案，原卷、RSA、配置和 15 秒租约保留，不写手工 READY 或修复证明。因为超出此前“首台追平后才更换第二台”的限定，已另行请求用户确认，尚未执行。确认前保持 Robot 正常停止。[具体维护方案](/Users/kong/.opentradingcore/mac-demo-20261201-232636/trade-receipt-maintenance-plan-20261203/plan.json)

原卷见证仍使用此前 `bfe6982…`，新 `525deba…` 未部署。根仓库本批将 Common／Trade gitlink 统一记录为 `920d460`／`fc14867`，仅发布候选并重新运行双架构门禁，现场集成与性能仍未通过。后文为原始推进记录，早期 NO-GO 和失败证据保留，不代表已覆盖当前状态。

适用于使用 Common opaque-v2 快照的 Order 和 Trade。归档任务部署在持有 Docker 数据卷的 Linux 主机上。Mac Demo 在原 Colima 虚拟机内运行该任务。

任务压缩主节点快照目录中已被当前指针替代的快照。当前指针对应的文件、之前两份原快照以及最近一小时生成的文件均保留原样。副本快照、恢复阶段证据、WAL 和提交索引由 Common 原流程管理。

任务核对原文件、封存元数据和解压后的 SHA-256，持久化压缩件后才释放原快照。原封存元数据保留在原目录。若在写完压缩件后中断，下一次运行会重新核验压缩件后继续。归档文件的 SHA-256 以解压后的原始字节为准。压缩件在本机保留至少 48 小时，过期后仅在较新的主快照指针和原封存元数据仍可核对时清理压缩件。

## 新机安装的归档接线（Linux 双架构候选实装已通过）

`install-public-simulation.py` 在保存集群就绪检查点后、创建十租户前调用归档安装器；恢复未完成安装时也重核。首次实际归档成功、systemd 定时器已启用且活跃才继续。脚本复用既有每十分钟／48 小时保留策略，绑定本次安装的原卷、ZooKeeper 地址和命名空间，并保留原控制认证及读写边界。

自动接线支持本地 Linux systemd Docker，以及 Mac 的默认 Colima。使用运行账户的 root 或免交互 sudo；不支持远端 Docker 或 Docker Desktop 作为该归档任务宿主。单文件安装包当前仍仅面向 Ubuntu 24.04，不能把双架构镜像可构建称为所有操作系统的一键安装均已验收。

可在已安装的对应源码版本中重核同一任务（会启用定时器并实际执行一次归档）：

```sh
python3 scripts/install-common-snapshot-archive.py sim-demo-YYYYMMDD-HHMMSS --zookeeper 127.0.0.1:23181
```

可加 `--check` 只读核对本地宿主、原 Docker 卷和 systemd 环境，不写配置、不启动任务。17:17 原 Mac 默认 Colima 检查通过。[GitHub 候选运行 46848717253](https://github.com/bliplink/dc-quant-deploy/actions/runs/46848717253) 已全部成功：AMD64／ARM64 空机安装均接通自动主快照归档，并通过十个有资金租户的浏览器交易验收。该批产物基于 `8d566d2` 和旧 Common；不包含本文新 Common 候选，不能混用两批验收结果。

此任务仅归档独立的主快照目录。WAL 的轮转、旧 Epoch 隔离和原始历史回收仍由已验证的 Common 运行时完成。

## 在 Docker 数据卷所在 Linux 主机启用

在仓库根目录操作。将 `volume` 设置为当前 Common Docker 卷名。可先运行不带 `--apply` 的命令查看归档候选数量。

```sh
volume=mac-demo-20261201-232636-ready
sudo python3 scripts/archive-common-snapshots.py "/var/lib/docker/volumes/$volume/_data"
sudo install -D -m 0755 scripts/archive-common-snapshots.py \
  /usr/local/libexec/opentradingcore/archive-common-snapshots.py
sudo install -m 0644 config/systemd/opentradingcore-snapshot-archive@.{service,timer} \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now "opentradingcore-snapshot-archive@$volume.timer"
sudo systemctl start --no-block "opentradingcore-snapshot-archive@$volume.service"
sudo journalctl -u "opentradingcore-snapshot-archive@$volume.service" --no-pager -n 15
```

任务每十分钟运行一次，每轮最多读取 4 GiB 原件，优先保证交易服务的 CPU 和磁盘调度。更换部署卷时，在新卷上启用定时器，并停用已退役卷的同名定时器。

Mac Demo 在 `/etc/opentradingcore/snapshot-archive/<卷名>.conf` 配置 `OTC_ARCHIVE_ZOOKEEPER=127.0.0.1:<原端口>` 和 `OTC_ARCHIVE_NAMESPACE=/otc/<原命名空间>`。每轮先在原卷排他锁内核验 48 小时保留期、更新的本地快照指针及原封存，再回收符合条件的冷压缩件。这个步骤可在 ZooKeeper 或 Docker 不可用时释放空间。

生成新压缩件时分别核对 Order 和 Trade 的分区。只有严格双副本 READY、两侧租约可见、当前 Epoch 没有隔离通知的分区参与。恢复中的分区会让行，其他符合条件的分区继续。运行中的批次约每分钟复核一次。每个服务都可使用本轮分配的源文件读入额度。当前主快照目录与恢复副本目录分离，旧版 `durableHandoff` 已关闭，因此原 Mac 可配置 `OTC_ARCHIVE_RETIRED_EPOCHS=true` 压缩已被本地较新指针替代的旧 Epoch 主快照。

原 Mac 的归档单元在专用 systemd drop-in 中启用了 I/O 统计，并将 Colima 数据盘上的归档进程限制为读取 20 MB/s、写入 8 MB/s。迁移时用 `findmnt` 和 `lsblk` 确认 Docker 数据卷所在设备，再设置 `IOReadBandwidthMax` 和 `IOWriteBandwidthMax`。

可以用 `--service order` 或 `--service trade` 预览单服务积压。在需要进行受限批次时，带 `--apply --service` 的调用必须提供原 ZooKeeper 地址和命名空间，脚本会核查指定服务的写租约及分区状态。它与常规批次共用原卷的排他锁，只访问指定服务的主快照目录。

原 Mac 的单服务试跑读取约 94.7 MiB，压缩四份 Order 旧主快照，释放约 82.7 MiB。解压抽查的 SHA-256 与原封存一致。试跑采用读取 2 MB/s、写入 0.75 MB/s 和 25% CPU 配额。

2026 年 12 月 1 日，原 Mac 的 Colima 数据盘达到 100%，Docker 健康检查和部分容器启动报空间不足。旧归档任务在健康检查失败后同时跳过了压缩和到期回收。现场按原 48 小时规则回收了 9,856 份旧压缩件，释放约 15.2 GiB。运行中的主快照、WAL、提交索引和账本继续由各自的恢复流程管理。

修复后的 23:00 自动批次压缩 88 份旧主快照，释放约 1.74 GiB。23:10 自动批次先回收 173 份到期压缩件，释放约 508 MiB，再压缩 93 份旧主快照，释放约 1.74 GiB，23:13 正常结束。两轮自动任务合计释放约 3.98 GiB。第二轮结束时，Order 有 252 个严格 READY 分区，Trade 有 19 个严格 READY 分区。其余分区仍处于单副本运行或恢复中。

只读检查确认 Order 的 P143 E8、P147 E6、P168 E4 和 P244 E6 都有一侧旧 WAL 的末帧不完整。两侧已认证前缀的 SHA-256 相同，累计提交索引逐字节一致。四个末条提交证书均通过原 Stage 和两侧物理公钥核验，分别对应序号 32,165、33,081、110,281 和 27,835。P168 的 B 侧还有完整的第 110,282 帧，现有提交索引未认证该帧。现役 Common 会保留残帧并拒绝从旧 WAL 继续恢复。

## 核验或恢复一份归档

先在独立目录解压。计算解压文件的 SHA-256 并与原 `.properties` 的 `sha256` 核对。若要将其用于恢复，继续走 Common 对原 Epoch、原提交水位和快照的核验流程。

## WAL 回收前的验证

Common WAL 和提交索引的自动封存与容量回收依赖运行时的日志切段、主备恢复边界及消费者水位。现有已验证的独立恢复检查点来自单副本恢复到严格双副本的流程。严格双副本之间切主时，新 Epoch 可以沿用旧 Epoch 的业务镜像及解码坐标。回收这些分区的历史前，必须证明新旧镜像的关系、旧轮的已提交边界，以及移开旧 WAL 后两侧仍能完成重放。

Order 投影、Trade 结算和 Trade 资金读模型使用各自的消费水位。Order 结算回执可能回查更早的原始撮合记录。归档任务只有在逐分区核对全部消费者和对应记录后，才具备回收相关历史的依据。

隔离目录中的最后一个 WAL 文件已删、目录尚未移除时，Common 候选代码会在重开原封存证明和重新核对消费水位后清理空目录。目录仍有残留文件时，继续验证原封存摘要并保留不匹配的内容。

## 全部历史容量收口的剩余边界

现有 `CommonCertifiedWitnessedReturnRunner` 轮转与原件压缩复用 Common 常驻恢复线程。它验证旧严格轮次的双累计提交索引、双退役签名及新轮次两侧安装后，回收冗余原件；历史查询仍通过 `CertifiedBusinessCommandRegistry` 核验并读取 gzip 原始字节。该步骤保留全部交易和索引，尚无到期删除能力。

| 必须核实的依赖 | 已有依据 | 仍缺的生产接线 |
| --- | --- | --- |
| 当前两侧独立可恢复 | `CommonCertifiedStrictReplicaAdmission.VerifiedCheckpoint` | 用同一原物理检查点授权实际保留边界，冷启动不再要求被合法回收的完整旧链 |
| SQL 投影与正式财务读模型 | Order／Trade 投影水位、Trade 财务游标均为数据库内原子持久化 | 将全部消费者的真实游标绑定到确切服务、分区、Epoch 与检查点，在回收排他锁内重读；缺失不能按已追平处理 |
| Order 待结算与待最终复制 | `OrderCertifiedMatchOutbox` 的原始撮合和确认记录 | 覆盖所有品种的原坐标引用；结算积压为零只是当次观察，不能充当永久删除凭据 |
| Trade 异步接管后重新预占 | `TradeSignedReservationHistory` 按原始已接受历史证明预占被排除且未重复执行 | 活跃订单仍可能引用旧预占；单看去重缓存中不存在，不能替代完整历史证明 |
| 文件到期、读者关闭与中断续办 | `JournalArchiveRetirementCoordinator`、`SnapshotRetentionFence`、现有排他读取屏障 | 复用这些组件，接入上述真实证明后才执行；日期或磁盘压力均不能单独触发删除 |
| 累计提交索引 | 当前两个原索引是严格检查点的重要验证依据 | 目前全部保留，尚无经完整验收的生产收缩接线 |

因此，“WAL 原件已经压缩”与“整体数据盘可以长期维持容量上限”仍须分开验收。后续收口沿用已批准的双签检查点方向，先独立验证完整冷重放与缺失／倒退消费水位拒绝，再接入业务；当前冻结候选不叠加新恢复协议。

## 2026 年 11 月 30 日原 Mac 恢复记录

Trade B 在 08:20 自动退出前因内存分配失败发生 19.18 秒 Full GC，超过 15 秒写租约。08:54，Trade A 也在一次 22.31 秒的 Full GC 后被隔离。同机的独立 256 分区复验随即停止，给现役重放让出资源。归档任务在恢复期间按规则跳过。十个模拟 Robot 的报价与点价间隔已临时从 3 秒调到 5 秒。

P185 的两侧物理 E6 检查点通过 SHA-256 比对。镜像沿用了 E5 解码坐标，解压后约 56.7 MiB。候选读取器可重开原件，读取到 239,071 条成交去重回执。JVM 分配采样显示，原程序重放后生成约 75.2 MiB 的 JSON，超出现役版本的 64 MiB 原始快照上限。该分区的两个租户仍需要完成新 Epoch 的双副本恢复。

Trade 候选将解压容量提高到 128 MiB，继续使用 32 MiB Common 传输上限和原有 JSON/GZIP 格式。大快照压缩从 JSON 写入器直接取字节，解压按核验后的长度分配，并跳过多余的 JSON 对象树。验收需覆盖两侧完整重放、相同快照摘要、独立物理回执、正确 Epoch 及真实成交。遇到超过旧解码能力的镜像，旧 Trade 进程会拒绝读取，因此还需要验证升级顺序。[Trade 快照候选](https://github.com/bliplink/com.app.dc.tradesvr/commit/6636d00a44bae2369015df90257ee4fc99aa8388)

Common 候选通过流式 SHA-256 核验已封存的镜像，并分别验证两侧 RSA 回执。独立试验用 16 MiB JVM 堆核验了 24 MiB 双签镜像，修改一个字节会被拒绝。候选 JAR 仍需通过完整的独立故障门禁。该修复和大快照读取器均处于候选阶段。[Common 候选](https://github.com/bliplink/com.app.common/commit/a10c6b89337c5cb03744b322956a99224485855c)

## 2026 年 12 月 1 日原 Mac 重建

原卷仍有 6 个租户未恢复，现场转入同一 Colima 上的重建流程。新一代 `mac-demo-20261201-232636` 由 `scripts/mac-demo-fresh.py --apply --verify-business` 安装，使用已独立完成双向进程故障和回主验收的 Common `f4f0739`，JAR SHA-256 为 `cd85cd93624262dddf6b689382aececedba193247aaa8433bc6729c0b06fa14e`。原一代停止后保留容器、数据库目录和卷，容器标识存于新部署目录的 `retired-containers.json`。

Order 和 Trade 各 256 个严格双副本分区完成新 Epoch 初始化。Order-only、资金成交、无成交 IOC/FOK 撤余、公开成交编号匹配和 Trade 资金持仓对账通过。修复后的快照归档定时器已切换到新卷，首次自动批次核对了两个服务的全部分区。新卷尚没有超过一小时保留期的候选。

旧模板未把公开模拟做市开关带入新一代。修复后，重建会保留 AdminSvr 和 RobotSvr 一致的公开做市开关及 AdminSvr 的报价预算。业务验收在当前 Mac 找到具备签名交易能力的 Python SDK 0.1.9。

公开试点 `G89JFS` 的 0.01 BTC 市价平多首次只成交 0.0069 BTC，剩余数量由 IOC 撤销。做市账户已有 10,000 模拟资金，报价名义预算从 1,000 调到 3,000 后，复测两次开仓和两次平仓各成交 0.01 BTC，37 条成交明细的手续费与盈亏逐笔核对，持仓和冻结归零。Playwright 从主站目录进入试点交易页加载了 BTCUSDT K 线，并收到租户对应的实时 WebSocket 更新。

十个租户逐个迁移，均核对了做市账户与独立点价账户的注资、实际挂单及点价成交。浏览器验收改为按成交编号核实最新成交，避免多笔成交跨过 30 行分页后误报。另一次试点平仓后，页面在 25 秒验收窗内仍保留旧持仓行，后端持仓已归零。之后 `A3W2CG` 的两次开平都观测到 WebSocket 快照和持仓同步。23:54 在 `B08ST8` 完成 0.01 BTC 双向市价开平、自动更新、手续费和盈亏对账，以及重复提交 1 USDT 模拟提现只扣款一次。

23:52:19 至 23:57:19，十租户稳态验收通过。记录到 662 次报价请求和 627 次点价请求，627 次点价全部配对到最终成交。2,003 条资金过账无配对差异，资金持仓游标通过，无超龄点价单和结算积压。Trade 收到点价请求到 Order 发布最终成交的 P99 为 46.131 毫秒。本轮使用十租户自然流量。Order 和 Trade 各维持 256 个严格双副本 READY 分区，四个进程重启次数均为零。23:58 主站和交易站均返回 HTTP 200，Colima 可用 19 GiB，新卷快照归档定时器处于 active，最近一轮正常完成。[十租户验收数据](/Users/kong/.opentradingcore/mac-demo-20261201-232636/robot-steady-10-155719.json)

## 2026 年 12 月 2 日 WAL 回收验证

00:02 至 00:12，现役两组双副本的 WAL 和提交索引的实际磁盘占用从 401,649,664 字节增至 500,432,896 字节，约 9.4 MiB／分钟。所有这些文件都属于活跃 Epoch 2。已有游标也都在 Epoch 2，分别覆盖 11 个 Order 投影分区、10 个 Trade 投影分区和 10 个 Trade 财务读模型分区。

Common 候选 `522364e` 可从持久化的 PREPARED 和 WRITER_SWITCHED 继续封存，核验新写入器、原提交水位及可读归档后才完成。回收作业每次根据原持久化阶段进入首次回收或续办。独立用例覆盖消费游标倒退、隔离后中断、末文件移除后中断和重复回收。40 项定向回归通过。候选 JAR SHA-256 为 `314f0c1e18c880ca898f7c6d043cf912a1b945ccbe5dfd026351531664f5bb90`。[Common 候选](https://github.com/bliplink/com.app.common/commit/522364e9ca0ff020b0dd1b67899c336a6c3e853e)

用该精确 JAR 在独立目录重开 P128 的两份旧物理投票者数据。独立子 JVM 在归档进入 QUARANTINED 后收到 SIGKILL，退出码为 137。新进程在测试消费水位仍处于 E3 时保留隔离文件，水位进入 E4 后自动续办并只回收一次。另行启动的两侧状态机从双签镜像和经认证的新 WAL 尾段恢复至相同字节。另一个真实 P000 严格对严格样本的当前坐标为 E4，镜像解码坐标仍为 E3，移开两侧旧 E2 WAL 后会被恢复入口拒绝。[独立进程回收记录](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/process-reclaim.log) · [回收后重放记录](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/post-reclaim-restart.log)

生产自动回收还需要活跃 WAL 形成可退休段、严格换代产生可独立重开的检查点，并接通真实投影、财务以及结算补读的持久消费证明。当前原卷未执行 WAL 回收。

00:34，候选 JAR 的 20 项独立进程故障用例全部通过。00:40，新卷自动压缩首批 26 份超过一小时原件保留窗口的旧主快照，释放 2,519,040 字节，两个服务均为 256 个严格 READY 分区。00:59，A/B 双向强杀、自动接管、追平和归位均通过。反向演练期间取走了已封存的 P128 E3 两份原始 WAL。A 与 B 均从既有双签检查点恢复，最终 256 对 WAL 与 256 对镜像逐分区一致。

01:06，第三次强杀和再次追平、归位通过，独立 Common 物理故障门禁最终为 PASS。凭据 SHA-256 为 `cb4c12abdc6d81bb156f7e350b9f1370a3296cab3a0677cf579edb1f4d1322d1`。01:07，原 Mac 两个服务仍各有 256 个严格 READY 分区，最近两分钟 10 个租户合计 229 次点价成交，资金过账无配对差异。Colima 可用 18 GiB。[完整物理验收日志](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/full-physical-gate.log)

### 严格换代检查点候选

07:11，Colima 可用空间降至约 8 GiB。确认上一代 `mac-demo-20261129-005941-ready` 没有运行中的挂载后，用现有工具清理超过 48 小时且经快照指针和封存校验的 5,330 份冷压缩件，释放 18,936,045,568 字节。现役卷、旧代原始 WAL 和仍保留的原始检查点未改动。07:24 Colima 和 Mac 均显示约 26 GiB 可用。

Common 候选 `767584a` 在独立目录验证了从严格双副本换代检查点启动的条件。旧 Epoch 的两个累计提交索引必须各自保存同一个已签名提交水位和摘要，并与两个旧物理退役签名完全吻合。新 Epoch 必须两侧各自完成镜像安装和签名。在移走一侧或两侧旧 WAL 后，检查点核验通过。索引缺失、剩余 WAL 损坏或一侧镜像缺失时拒绝恢复。仍从旧 Epoch 读取的请求继续要求该坐标的历史数据。40 项定向回归通过。候选 JAR SHA-256 为 `ef9762962aac89a6121af331c7e43f5b334ea9d3be3ebee82172ccd97916fca0`。[Common 候选](https://github.com/bliplink/com.app.common/commit/767584ac35ac7d2e554eeaafd0ca7926436fa0d1)

07:23，现役 Order 和 Trade 各有 256 个严格双副本 READY 分区。最近两分钟十租户共 399 笔点价成交，资金过账无配对差异。公网主站和交易站均返回 HTTP 200。07:20 的现役快照任务成功压缩 38 份旧快照，释放 194,609,152 字节。活跃 WAL 自动轮转和回收仍未开启。

07:28，候选 `07ea5b4` 把严格换代检查点接入原回收门禁，只授权确切的前一 Epoch 和完整已提交水位。消费者仍处于旧 Epoch、归档来自另一个 Epoch 或水位不一致时，回收门禁继续拒绝。独立测试从两个节点分别执行真实 Common 冷重放，核验相同业务字节和旧游标拒绝行为。42 项定向回归通过。封存 JAR SHA-256 为 `f0149d4a82b0fc3c4e03ed38a98a5a7ea023bd905c965e889692b39e52394f5d`。[Common 提交](https://github.com/bliplink/com.app.common/commit/07ea5b4e39cd273a2314d1ba2074e76f6c04166a)

07:29，活跃 Epoch 2 的 WAL 和提交索引合计约 6.02 GiB，Colima 和 Mac 各有约 25 GiB 可用。两侧累计提交索引仍需保留。生产回收需要自动轮转形成退役段，且真实消费证明必须覆盖 Order 投影、Trade 投影、资金读模型及按原坐标补读的结算请求。前序候选 `767584a` 的独立真实进程故障验证正在运行。

07:37，候选 `94cc014` 在受保护的 ZooKeeper 命名空间带两侧独立 JVM 完成自动轮转。P000 达到测试阈值后从 Epoch 2 进入 Epoch 3，随后自动回到 Home Primary 的 Epoch 4，两侧原会话始终存在。P001 保持 Epoch 2。E2 与 E4 各自的两份物理 WAL 完全相同，E4 继续接受实际双副本提交。复制这份物理证据后移走两侧 E2 原始 WAL，再分别重开 A、B 的检查点并核验 E4 尾部的真实双签提交。仍请求 E2 的历史读取被拒绝。从封存 JAR 重跑自动轮转也通过。JAR SHA-256 为 `ed294b1dc444df860e440cf800fbfa0af56af787e98757046ac8f5ac48d1a3de`。[Common 提交](https://github.com/bliplink/com.app.common/commit/94cc014d4ca3e4cf629e296b49a788db84ad383d)

07:38，前序候选 `767584a` 的整套故障门禁发现一项失败。带着未完成备节点安装记录重启后，P002 在用例的可写窗口内未持有物理写入器。窗口结束时其 ZooKeeper 状态已是 Epoch 4 READY，仍无实际 ACK。最新封存 JAR 正在单独复测。线上 P1/P2 发布状态为 NO-GO。

07:40，上述未完成安装重启用例用轮转候选的封存 JAR 独立复测通过。07:43，候选 `96e87ac` 补齐了压缩 WAL 原坐标读取。旧 WAL 原件已移走时，读取使用受原提交签名约束的压缩件并验证完整摘要。独立用例核对了原 Epoch、序号、业务字节、再次导出及损坏拒绝，42 项定向回归通过。最新完整真实故障门禁已启动。封存 JAR SHA-256 为 `9c9c94615c6326f364cc12d1369c7f6f242ea672b8976e23782f39d38f8fa3a6`。[最新 Common 提交](https://github.com/bliplink/com.app.common/commit/96e87ac7c321e1340ec6590997eacf246bdb8a3c)

07:44，现役近两分钟十租户有 350 笔点价成交，资金过账配对差异为零。Colima 可用约 25 GiB，Mac 可用约 24 GiB。实装回收还缺现役各消费水位与两侧物理归档状态的联动验收。

### 13 时继续上线验证

13:13，现役 23 个容器仍运行，四个投票者持续运行约 14 小时。最近两分钟十租户有 207 个唯一成交编号，606 条资金过账，配对差异为零。候选 `96e87ac` 的完整故障门禁最终有一项失败，测试未观察到重启备节点短暂处于 Epoch 3 的物理副本，证据目录中已经存在 Epoch 4 的 Home 业务提交证明。修正测试，使真实 Epoch 3 副本探针完成后才允许该测试发起 Epoch 4 CAS，独立复测通过。该测试仍要求实际 WAL 及状态重放，不用 READY 替代物理验证。测试提交 `eb366d8`。

13:15，按已有清理旧模拟盘的授权，核对废弃的 `mac-demo-20261129-005941-ready` 卷仅被 20 个已退出的旧代容器引用，未被现役服务挂载。保存不含环境密钥的容器、镜像和挂载清单，禁用旧代归档计时器后，移除这些旧容器及该旧卷。现役数据卷、出生凭据和原 RSA 身份保留。Colima 可用空间从 16 GiB 回升到 107 GiB，执行文件系统 TRIM 后 Mac 可用空间约 113 GiB。[清理凭据](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/obsolete-generation-cleanup-1315.json)

正在验证复用原 Common 常驻执行器的原始 WAL 压缩回收。每个旧严格 Epoch 必须先独立核验两份原累计提交索引、两个物理退役签名、下一 Epoch 的双签检查点及两个实际安装记录。两个原节点分别生成和完整回读校验自己的 gzip 历史后，每个节点仅在本地排他文件锁和当前物理授权有效时回收自己的冗余原件。零提交、未确认尾部、签名不符、读者仍持锁和压缩件损坏时保留原件。该步骤保留全部历史交易及原提交索引，不等于已实现历史过期删除或全目录容量上限。

13:35，新增真实进程用例通过：自动换代、两侧冗余原件回收、原坐标历史可读，以及两个进程随后冷重启、实际重放和新的双副本提交。候选为 `84f2d1a`，冻结 JAR SHA-256 为 `b72f3ef35b45734dfd3a6d3b71de3154652730cd49090133541a65cb52b3e455`。完整资格验证尚未完成，现役仍运行原 Common，自动 WAL 回收未启用，发布状态保持 NO-GO。

### 13 时现场退化和容量核验

13:35 的现役复查失败，十租户暂无有效报价和成交。Trade B 在 13:19 自动重启一次，随后持续从原数据重放；另三侧未重启。首批错误显示，在原始 WAL 已追加、核验物理记录时，Common 的控制授权暂不可用，随后保护性隔离。该事件与旧代卷清理及 TRIM 的时间重叠，尚不能把关联认定为因果。暂不继续磁盘维护，未放宽租约或修改签名、ACK 及隔离门禁。

13:49，两组清单均已回到 256 个严格双副本 READY 分区，Home A/B 各 128 主分区。但 Robot 仍失败，清单恢复不等于业务恢复。

13:54，只读读取两侧最新原始快照并逐份核对 SHA-256，11 个分区合计保留 286,097 条客户请求号记录，超过节点级默认受理上限 200,000。两侧运行时还保留对方主分区的记录，因此不能把单侧主分区计数当作节点总量。十个 Robot 均报告 `ORDER_BUSY_RETRYABLE`。24 小时去重保留期尚未到，不能为恢复报价而提前删除记录。[只读容量凭据](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/order-snapshot-admission-capacity-1354.json)

本机和模拟安装配置将上限改为 600,000，明确保留 86,400,000 毫秒。该值按当前十租户自然流量预留约一天的请求号容量，不是生产吞吐承诺；达到上限仍拒绝新请求，已有去重记录和撤单路径保留。先用原已验证 Common 对 Order A 做受控滚动更新，全部物理双副本追平且原 WAL/镜像一致后再更新 B；当前 JVM 堆和容器内存上限不变。配置备份及变更摘要保存在现役部署目录 `order-admission-capacity-20261202-1355`。完成更新后仍须重新核对十租户报价、成交、财务和实际内存。

14:01，用只读诊断核对 B 的实际运行时：`entries=286097`、`maxEntries=200000`、`retentionMillis=86400000`、`availableNewLanes=8`、`pendingBooks=0`。这确认当前新单被去重容量上限拒绝；它不能解释更早的控制授权故障。接管会令一个节点承载全部分区的历史，容量预算必须覆盖全量，不能只按平时一半主分区计算。A 的新进程已读入 600,000 上限，仍在恢复历史。[运行时容量观察](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/order-capacity-observer-1401/cached-b.txt)

### 原卷 Common 升级准备

滚动维护工具新增显式 `--qualified-common` 参数。候选必须通过 `require_complete_qualification` 的精确 JAR 全门禁；两个见证必须先使用该版本并保留原只读投票者卷挂载。每个 Common 升级镜像还必须保留原镜像的业务类、Shared 及其他库的实际 SHA-256，以及入口、启动环境、工作目录和用户。逐台更新仍使用原真实租约、见证接管、自动追平和原 WAL/镜像一致性检查，没有新增 READY 或写入授权。普通业务更新继续要求原 Common 字节完全一致。15 项发布守卫回归通过，完整故障结果目录尚未生成时，真实发布检查拒绝候选。

另行从实际运行 JAR 和冻结候选读取 class 文件，核对 584 个公共类的公共／受保护成员描述符及修饰符，没有发现缺失。这只证明本次静态 API 保留，不能替代网络兼容性及真实混合版本维护验收。[二进制 API 核对](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/common-binary-api-comparison-1410.json)

### 14 时恢复及故障门禁复查

14:12，Order A 容量更新完成，原不可变 WAL 及镜像核验一致；四个现役投票者的只读物理核查全部通过，各有 256 个分区角色、128 个 Home 写入者和零恢复预留。随后才开始 Order B 同样的受控更新。14:17，十租户均有报价，两分钟内有 236 个唯一成交编号，651 条财务过账，配对差异为零。此时 B 尚在返回，因此该结果只代表业务恢复，不代表双副本维护结束。

14:27，新候选完整原生故障组出现必测失败：整节点租约过期后的 B 连续重启，无法重新加入。保留原始失败现场，不接受该候选发布。现场 P052 停在严格模式的保留主节点恢复；测试直接创建返回节点租约，阻挡对端要求旧副本离线的退役步骤。现役 Order、Trade 已使用 `awaitReturningLease`，该测试此前仅在异步整节点场景接入此入口。修正测试，使严格、异步整节点场景都使用受认证命名空间及同一正式入场入口，正在重新验证；没有放宽签名、物理 ACK、Epoch 或租约。

14:34，现役 B 的只读恢复观察已经推进到 P155，尚未完成整份物理双副本回归。期间部分租户短时降级，不能用 14:17 的成功替代后续持续验收。Common 发布仍为 NO-GO，自动 WAL 压缩回收尚未部署。

新增 `scripts/build-mac-common-overlay.py` 只在精确候选的完整资格证明通过后构建镜像：保留现役业务镜像全部字节，仅替换 Common JAR，保存原始镜像和资格证明摘要；不会自行部署。候选缺失、仍在运行、JAR 被改动或物理结果失败时，均在 Docker 操作及创建输出目录之前拒绝。连同滚动更新守卫，16 项回归通过。

14:44，修正正式入场入口后的整节点失效用例单独通过，两侧实际证明均为 `roles=256 writers=128`，原存活侧和返回侧持续存活。测试提交 `40df4c1`，生产源码和 JAR 字节未变。原候选必测失败的日志和资格状态保留为 NO-GO，停止其余重复测试，在新的冻结目录对同一 JAR 从头重新执行完整资格验证。[实际角色证明](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/whole-node-production-admission-1444.txt)

Order B 原 30 分钟观察窗口超时，保留原证据；核对同一进程仍在推进且 Epoch 均在原预期范围后，仅延长只读观察，没有再次停止或替换 B。返回最终完成，两侧不可变 WAL、镜像哈希一致；四个投票者实际角色复验通过，各 256 个角色、128 个写入者、零恢复预留。十租户恢复 400 个有效挂单，近两分钟 248 个唯一成交编号、692 条资金过账，配对差异为零。[返回完成](/Users/kong/.opentradingcore/mac-demo-20261201-232636/ha-order-b-term-gzme8g9p/evidence.json)；[实际运行角色](/Users/kong/.opentradingcore/mac-demo-20261201-232636/physical-runtime-phkhimpb/proof.json)

14:54，公网浏览器按 0.01 开多、平多、开空、平空全部通过；四笔交易的成交历史和持仓均自动更新，成交对手为独立已注资做市账户。客户余额按真实手续费及盈亏核对，持仓和冻结归零。出金 1 后重发原请求，余额只扣一次。单撤、两笔全撤、8 类条件／跟踪委托撤单也通过。[公网验收](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/public-001-after-capacity-1454/funded-maker-acceptance.json)

准备见证维护工具 `scripts/roll-mac-common-witnesses.py`：完整候选资格、镜像及原双副本运行状态必须先通过，才依次更换两个见证；保留原命令、环境、身份挂载、只读投票者子目录及原收据卷，保留已停止旧容器。异常时保留现场，不自动启动第二个签名进程。该工具尚未用于现役；未完成资格时同样在 Docker 操作前拒绝。对实际两侧见证的只读启动参数核验通过，变为可写的投票者卷会被拒绝。

14:58，十租户匿名公网交易页逐一验证历史 K 线和实时更新，历史均有 172–177 根，页面脚本错误为零。手机 390×844 视口另行等待历史加载及两次实时更新后再截图，避免把切换布局时的初始化画面当作最终状态。[十租户行情凭据](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/public-chart-readonly-1458/result.json)；[手机行情凭据](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/public-chart-readonly-1458/mobile-result.json)

14:51–14:56 的实际 Robot 日志窗口包含十租户、738 次成交执行，配对延迟样本 737 个，Trade 入口到 Order 成交发布 P50 31.42 ms、P95 66.734 ms、P99 148.5 ms。该窗口有后台 Common 资格验证，不能当作独占机器的容量测试，更不能视为持续 1,000 笔／秒、端到端 P99 ≤20 ms 验收通过。[原始统计](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/robot-observation-after-capacity-1456.json)

随后保持原 Robot 流量，对未改变身份的四个投票者采集限时 JFR，明确排除性能验收口径，无事件丢失。Trade A 观察到业务分区锁等待，最长约 1.44 秒；源码显示 `TradeBusinessSnapshotCapture.sealCommonCertifiedOpaqueSnapshot` 的外层业务锁覆盖 Common 快照的最终文件封存阶段。该阻塞可与热路径竞争，后续应核验将已捕获的不可变镜像封存移出业务锁的方案，同时保持捕获时业务锁与 Common 提交锁的现有顺序和原始提交证明。当前没有将这项性能改动混入冻结的 WAL 候选。[JFR 诊断摘要](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/steady-diagnostic-jfr-summary-1503.json)


### 15:48：真实滚动兼容性暴露并修复快照封存中断

先在独立物理投票者中分别保持旧 A／新 B、新 A／旧 B，使用各自版本编译的测试业务适配器及每进程唯一 Common JAR，验证真实复制、严格写入不确定尾部隔离和恢复。初次把新版本的包内测试回调运行在旧 JAR 上产生 `AbstractMethodError`，属于私有测试适配器不兼容，该次不计为线上接口兼容证明；后续使用对应版本适配器，两种固定版本组合均通过。

再验证同一数据卷上的旧进程退出、新进程重开。一次原主返回中，旧进程被强杀时恰好留下已落盘快照镜像、尚未原子发布元数据；原实现永久拒绝该镜像，后续自动重试也不能完成。保留失败的物理目录和实际加载 JAR 摘要，不把前一次通过结果覆盖此失败。原冻结候选完整资格验证已标记被替代并停止，未部署到现役。

Common `e8f6dea` 对原封存步骤补齐重试：用分区文件锁隔离封存发布者，缺少元数据的镜像始终不能作为检查点；只有原镜像与独立 staging 均通过原请求摘要和大小校验，才保留原镜像字节并完成元数据封存。损坏原件、符号链接、已发布元数据但镜像缺失等情况继续拒绝；失败重试保留原件。没有新增证书、WAL 或 READY 授予。8 项回归全部通过，其中物理发布互斥和中断重封存在现役旧 JAR 上均稳定失败。[旧版回归](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/snapshot-seal-old-runtime-regression-1546.log)

新冻结 JAR SHA-256 `bfe6982c679922e92e150614518b1741dd99338d4e196dd945cedad5bbef97d6`。原主／接管节点两种原卷升级恢复均通过，原始进程实际加载旧 JAR `cd85…a14e`、返回进程加载新 JAR `bfe6…7d6`，各自对端保持旧版。新 JAR 的完整资格验证于 15:47 从头开始，未复用旧 JAR 的结果；发布仍为 NO-GO。[逐进程实际 JAR 兼容证明](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/rolling-common-seal-upgrade-1548/verified-compatibility.json)


发布工具补齐 `--common-wal-rotation-bytes`：只接受已通过完整精确 JAR 资格的维护，非零阈值还须现场核对对端实际 Common JAR 已升级；保留原 ACK 环境、内存、数据挂载及其他启动参数，拒绝重复或冲突 JVM 属性。初次 A/B 混合版本期间维持轮转关闭。准备在两侧完成升级后逐台配置 256 MiB 阈值（须小于原恢复预算），每次仍等待原严格 Home 回归和物理数据核验；当前尚未执行。已开始的合格 Common 返回允许携带同一资格继续只读观察，不再强制提供会触发新替换的镜像参数。20 项滚动守卫及未完成资格拒绝发布测试均通过。


16:01，原 Mac 四个投票者的实际角色再次全部通过；16:10，十租户维持 400 个挂单，两分钟内 262 个成交编号，财务配对差异为零。50 个余额记录无负保证金／冻结，48 个持仓记录无负数或超额锁仓。16:00、16:10 的自动主快照归档均成功。

16:00，新候选的 `live-local-private-tail` 在第一次快照指针等待处失败：实际分区仍为原 E2 严格状态，节点存活，最后一次读取正逢认证控制窗口续约。驻留任务最短 250 ms 才访问一个副本，128 个副本需至少 32 秒；46 秒测试窗不足以稳定覆盖重试。测试 `a3975e5` 允许三个真实巡检周期（110 秒），不改变 15 秒节点租约和任何认证判据。该用例单独通过，未发布尾部未当作提交，原进程完成本地重放和继续写入。新冻结目录的生产 JAR 与 `e8f6dea` 完全相同，16:09 重新开始完整资格验证，现役未更新。

发布凭据新增专门的物理 WAL 回收审计：核对两侧 E2 原始文件确已消失、各自唯一 gzip 的原坐标和原累计提交摘要仍匹配，并核对冷启动后的 E4 新提交摘要及两侧数据一致。没有该精确凭据时，即使 Common 的其他故障资格通过，工具仍拒绝启用轮转。原生测试数统计同时支持同一行 `@Test public...`，避免遗漏新增轮转用例。该审计只核对真实 Java RSA／隔离演练后的文件一致性，不能单独授权 ACK 或发布 PASS。


### 16:36：新机安装保持精确功能资格

候选镜像仅在同一 Common JAR 的完整物理验收包含自动轮转、双侧原 WAL 回收和回收后冷启动证据时，才携带 `dc.common.wal.reclaim.p0.sha256`。一键安装核对 Order、Trade、MD、Gateway 的 Common 摘要和功能资格一致；只对具有该精确资格的 Order/Trade 正式运行阶段配置 256 MiB 轮转，出生阶段不启用。旧镜像维持轮转关闭，错误摘要或不一致能力拒绝安装。5 项回归和 Python／Shell 语法检查通过。该配置接线尚未在新候选新机实装中验收。

16:28 原 Mac 十租户仍有 400 个报价单，最近两分钟 207 个实际成交，630 条正式资金流水、配对异常零，投影落后 2 秒。新 Common 尚未部署。GitHub 运行 46830938425 的旧 Common 双架构核心镜像构建已通过，Linux AMD64／ARM64 的全新业务安装仍在执行；不能据此称新 WAL 回收已发布。


16:39，将现役自动主快照归档脚本、systemd 服务／定时器和 14 项防误删回归纳入发布源码。三个源文件与原 Colima 实际安装文件逐字节 SHA-256 一致；脚本摘要 `9a23aebdad49800942ac27a49114951df27c78b9b8118643174bfb7b6c7968b2`。16:31 的自动执行成功。该步骤归档既有已运行实现，没有新建任务或改变现役调度。新机安装自动配置 systemd 尚未接入，不能把源码入包称为新机归档已启用。

### 16:45–17:03：现役短时退化与自动恢复

16:45:35，Trade A 的 P044／P082 在 `CUMULATIVE_REPLICA_WAL_AND_COMMIT` 等待对端确认超时；随后其他活动分区也进入隔离和自动恢复。原请求时限是 3 秒，旧 Epoch 按原规则停止写入。16:50 的实际角色观察拒绝 PASS；随后控制面采样为 253 个严格 READY、3 个 RECOVERING。两分钟业务窗口降为 1 个有效报价 Robot，仅 2 个租户有正式资金流水，因此没有把容器存活报告为业务正常。

原四个投票者均无新增重启。采集的恢复堆栈显示 A 在重读旧 WAL 验证摘要，B 在还原成交去重状态；这一窗口的 G1 Young GC 最长约 1.81 秒，没有 Full GC。资格测试与原 Mac 共享 CPU／磁盘，但尚无足够证据认定某一后台任务是唯一根因。仅将独立资格测试进程降为 nice 15，保留原业务优先级、3 秒请求时限、15 秒写租约及全部 ACK／隔离检查。

17:01，Trade 控制面自动回到全部 256 个严格 READY 和 Home 分工；17:03 四个投票者实际角色、水位准入及零恢复预留均 PASS。十 Robot／400 个报价恢复，两分钟 239 个实际成交编号、758 条正式资金流水、配对异常零，投影落后 1 秒。没有人工重启、变更租约或删除原卷。[真实角色复核](/Users/kong/.opentradingcore/mac-demo-20261201-232636/physical-runtime-o3mlq2tq/proof.json)

同一时段，新 JAR 的双侧冗余原 WAL 回收、回收后两个物理进程冷启动重放及新严格 ACK 演练通过；完整 interrupted Home 测试在 660 秒观察窗内未完成。保留的终态仍有分区持续推进到 P080，一轮只有 71 个预期 Home 返回完成，不能称整体资格 PASS。失败轮次为 NO-GO；停止其余隔离测试，17:09 用相同冻结 JAR、相同原始测试断言／期限从头复验全部必需阶段，仅将物理 JVM 组改为串行并降低 CPU 调度优先级。

### 新机归档自动接线

归档安装器的 4 项回归通过：只接受本地 Linux／默认 Colima、核对原卷及控制命名空间、首次归档必须实际成功、定时器必须已启用和活跃。安装检查点先保存，归档失败时保留原集群，重跑同一安装继续核验。大积压首次运行的安装观察上限为 15 分钟，不改变实际归档策略或业务租约。新机实际安装仍需 CI 验收，原 Mac 的现役归档未在此步骤改动。

GitHub 运行 46830938425 已全部成功：Linux AMD64／ARM64 全新安装、十个有资金做市租户、通过真实交易页成交，以及生成单命令安装包。该运行包含旧 Common `f4f0739`，不包含新增 WAL 回收或这次安装归档接线，不能将其当作新功能发布依据。

### 17:20 恢复后的结算与过账复核

实际主节点查询覆盖 Order 全部 256 分区和所有品种，十租户均无未结算或等待最终复制的记录，也无超过 30 秒的结算积压或超过 300 秒的最终复制积压。[结算核验](/Users/kong/.opentradingcore/mac-demo-20261201-232636/settlement-backlog-7c848d20/proof.json)

只读过账核验按持久化成交回执逐笔核对 maker／taker、成交数量价格、手续费和已实现盈亏。平仓可能增加盈亏过账，因此不能按固定十条变更或每对成交恒有两条总过账来计数。两条手续费仍为硬要求，盈亏缺失、金额不符或无原成交回执的过账均拒绝。17:25 的一致 SQL 快照覆盖十租户，248 组财务成交含 496 条手续费、202 条已实现盈亏，无差异；这不替代 A/B 故障或容量验收。[业务核验](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/live-business-1725.json)

### 17:37 完整故障门禁进度

同一冻结 JAR 的四项在线 LOCAL 恢复、329 项安全回归、96 MiB 堆大历史读取、历史前缀，以及四项冷恢复（含 256 Home）均通过。新的串行真实进程故障门禁已开始，保持原始观察期限与验收条件；完整资格仍为 RUNNING，生产发布仍为 NO-GO。

17:33–17:36 再次从公网逐个打开十租户交易页，分别核对租户身份、历史 K 线和对应实时主题，十个均通过且无页面脚本错误。[只读浏览器记录](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/public-chart-readonly-1733/result.json)

### Trade 去重容量与发布源码复核

17:46 原进程标量只读观察显示，Trade A 保留 727,401 条执行去重、362,835 条终态记录，Trade B 分别为 724,411 与 361,345；配置上限均为 1,000,000。两侧采样时刻和备节点重放进度不同，此观察不要求数量实时一致，也不替代签名状态核验。占用已约 73%，现有整节点淘汰顺序还需独立验证多租户恢复确定性；本次未删除记录或提高上限。[只读容量记录](/Users/kong/.opentradingcore/mac-demo-20261201-232636/trade-dedupe-capacity-i99v_vo9/observation.json)

新增只读命令 `python3 scripts/inspect-mac-demo-trade-dedupe-capacity.py <原部署目录>` 只返回近似标量计数，不遍历全局队列、不导出交易负载，不修改去重状态；输出不是恢复或回收授权。

Trade 大快照候选源码按现役不可变 classes／lib 独立编译，11 项测试通过，覆盖超过旧 64 MiB 上限的完整压缩镜像、原线格式兼容、错误解压长度拒绝及必要去重字段检查。源码提交 `18acf4919dab18add4b65e8cf37c45609313e738` 已推送；其余未完成的原生改单改动继续保留为未提交，不并入该修复。[选定源码验证](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-snapshot-source-verification-1751/proof.json)

18:00 只读复查仍为十 Robot／400 报价，最近两分钟 163 组财务成交、484 条手续费及盈亏过账，无配对差异，投影落后一秒。[业务观察](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/live-business-1800.json)

### Trade 去重的独立隔离缺陷（已复现，尚未修复）

用现役原始 Trade classes／lib 启动两个独立业务对象。每个租户内部均依次处理完全相同的 1,000 条执行，两个对象只改变租户之间允许独立发生的交错顺序；测试上限设为现有码允许的最小 1,000，现役上限未修改。达到上限后，租户 A 在一个对象上剩余零条记录，在另一个对象上保留 1,000 条。断言按预期失败，原日志保留。[失败复现](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-dedupe-isolation-regression-1806/proof.json)

根因是 `ExecutionDeduplicator.trim()` 根据节点级全局插入顺序删除业务记录。不同 Common 分区允许交错执行，单分区的业务结果却受其他分区影响；这会妨碍独立重放后的镜像一致性。该失败不证明现役已丢资金，也不能靠提高上限或放宽镜像校验解决。当前 Common 候选继续独立验收，Trade 长期多租户恢复与整体稳定性仍为 NO-GO。修复须保留资金执行去重和既有待结算／撤单能力，单独验证恢复顺序与容量边界。

### 18:25 验收进展与发布边界

- Common `a3975e5` 的冻结 JAR `bfe6982c679922e92e150614518b1741dd99338d4e196dd945cedad5bbef97d6` 已完成 329 项安全检查、21 项物理进程故障检查，以及被二次中断的 256 分区只读回归；最后一项核对两侧 256 份 WAL 和快照一致。完整双向故障门禁仍在运行，尚无完整资格证明，不可据此替换现役 Common。
- 18:16 现役十租户仍有十个 Robot、400 笔报价；两分钟内核对 292 组财务成交、584 条手续费和 314 条盈亏过账，配对差异为零，SQL 投影未落后。[只读业务核对](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/live-business-1818.json)
- GitHub 候选运行 `46848717253` 已完成全部服务的双架构构建，目前开始 AMD64／ARM64 空机安装验收；该运行基于 `8d566d2`，使用旧 Common，不能证明新 WAL 回收候选通过。
- Mac 数据卷约 83 GiB、Colima 数据盘约 104 GiB 可用。本轮没有重启或替换现役服务，也没有删除交易数据或原始签名材料。

Trade 去重修复不得把 Order 客户请求号的“至少 24 小时”规则直接套用到资金执行记录。内部结算可能延迟重试，仍需证明已结束生命周期及所有待处理引用均已越过回收点；在该证明接通前，不能按墙钟、SQL 缺行或全局条数删除资金幂等记录。也不能通过每租户放大同一个上限，把节点内存增长伪装成容量问题已解决。

可重复执行的离线验收为 `tests/check_trade_dedupe_isolation.py`，输入为只读导出的 Trade `classes` 和 `lib`，输出必须使用新的绝对目录。它不连接数据库、ZooKeeper 或运行中的交易进程，故障时返回非零并保存 `NO_GO`。在现役原始类上，两种处理顺序的执行记录和终结记录均为 `0/1000` 对 `1000/0`；未提交任何到期回收事件时，检查还要求各租户完整保留自己的 1,000 条记录。此检查只证明业务隔离不变量，不能替代资金端到端或 Common 恢复资格。[已跟踪检查结果](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-dedupe-isolation-tracked-1841/proof.json)

## 2026 年 12 月 2 日 Order A 原卷更新与观察器修复

Order A 已在原卷更换为合格 Common `bfe6982c…`，业务类及其他 JAR 字节保持原样，首台轮转参数为零。原 B 自主接管全 256 分区用了 228.932 秒；A 返回后恢复全量严格 Home 用了 546.475 秒。此耗时明显偏长，不构成低延迟或恢复时限达标结论。两侧 512 组退役 LOCAL WAL／恢复镜像实际哈希一致，原 A 容器保持停止。

原演练的物理验证完成，但 Robot 观察器仍依赖已取消的 `ROBOT_T420_PHASE` 调试标记，返回失败。保留该次 `stage=failed` 证据，不覆盖成 PASS。替代观察器从原始 Docker 时间戳识别 Trade 实际收到的双边报价／IOC 和 Order 实际发布的成交，按请求／成交编号去重并排除演练前编号；各流独立保留原 100 秒最大间隔，不改变 Common 的控制和授权。

原始日志补充核验：接管窗口有 239 次新报价、36 个 IOC 请求、35 个不同成交；最大间隔分别为 70.080／72.168／73.331 秒。返回窗口有 328／84／84 个对应事件，最大间隔 36.831／44.953／44.801 秒。全部对应成交核对原 Trade 财务坐标和双方手续费／可选盈亏过账。历史补证的返回终点明确采用原失败文件在物理核验后的修改时间，不能当作 Common 控制授权。

之后另做只读补验：原 A、新 A、原 B 身份符合更新记录，Robot 身份未变；Order 当前 256 分区逐条等于原演练严格 Home 终态；Trade 也为 256 严格 Home；四个真实 JVM 各安装 256 角色、开放 128 写分区、恢复保留数为零；512 组物理文件重算仍一致。十租户新的两分钟财务复核通过，131 组成交、402 条过账无差异。Trade B 的历史重启计数仍为原记录中的 1，进程启动时间未变化，不将其说成零重启。

[原始失败记录](/Users/kong/.opentradingcore/mac-demo-20261201-232636/ha-order-a-term-j4oki3c8/evidence.json)；[历史流量及财务补证](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/order-a-robot-business-review/proof.json)；[独立物理与十租户补验](/Users/kong/.opentradingcore/mac-demo-20261201-232636/order-a-final-supplement-6ydjnltu/proof.json)。原始失败记录和两份补证共同说明 A 可继续本次滚动维护；不宣告整套业务 HA／性能或长期容量通过。观察器 12 项回归及滚动脚本 22 项回归通过。接下来先更新 B，只有物理对端也已升级才能开启非零轮转。

## 2026 年 12 月 2 日 Order B 完成、Trade A 连续性失败

Order B 的原卷更新完成，状态 `COMMON_PHYSICAL_AND_ROBOT_TRAFFIC_PASS`。A 接管全部分区耗时 130.377 秒，B 返回全部严格 Home 耗时 497.262 秒；512 组 WAL／恢复镜像无差异。接管窗口成交最大间隔 95.924 秒，返回窗口 19.679 秒，双方手续费及盈亏过账通过。更新后十租户复核 189 组财务成交、574 条流水无差异。[Order B 证据](/Users/kong/.opentradingcore/mac-demo-20261201-232636/ha-order-b-term-gm80jh0s/evidence.json)

Trade A 更新时，原版 B 接管全部分区用了 227.825 秒；新 A 返回全部严格 Home 用了 719.322 秒，512 组物理文件一致。但是实际租户 A3W2CG／P044 从停止 A 到新报价等待 112.916 秒，到首笔 IOC／实际成交等待 117.030／117.066 秒，超过原 100 秒连续性门槛。因此原演练保留 `stage=failed`，**不得改成通过或提高阈值**。[原始失败证据](/Users/kong/.opentradingcore/mac-demo-20261201-232636/ha-trade-a-term-deuvs6jm/evidence.json)

只读时间线显示，P044 在 11:57:59.808 UTC 获得单副本授权，0.16 秒后收到新报价；主要等待发生在 Common 接管控制阶段。窗口内后续 23 笔成交具有原始 LOCAL 资金提交，A 返回后已逐一核对原财务坐标和完整双方过账。该复核只证明资金处理收敛，不能消除 117 秒可用性失败。[修正后的完整时间线](/Users/kong/.opentradingcore/mac-demo-20261201-232636/ha-trade-a-term-deuvs6jm/takeover-gap-readonly-v2.json)；[23 笔成交财务核验](/Users/kong/.opentradingcore/mac-demo-20261201-232636/ha-trade-a-term-deuvs6jm/local-executions-post-return-financial-review.json)

Trade A 返回后最新两分钟，十个 Robot 都有实际成交，171 组财务成交、514 条过账配对无差异，投影年龄 2 秒。[现场复核](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/live-business-after-trade-a-physical-return.json)。当前不追加 Trade B 故障或 A 轮转参数更换；先保留已恢复的业务，独立处理控制等待。

冻结的调度候选 `f2b0725`／JAR `525deba3002c82a152fb78dbfa92fd0b5af5b73e69dc62826e984def390f913c` 只让独立见证收到清单变更时，在原冷线程合并排队重试；每次仍走原物理、RSA、WAL、隔离核验，保留 250 毫秒轮询作为证据文件尚未发布或订阅不可用的后备。没有增设业务恢复协议、签名判据、控制开关或 ACK 例外。6 项单测通过，新增纳入完整安全门禁；完整 P0 正在独立串行复验，**尚未证明现场接管耗时改善，未部署**。[候选资格进度](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/witness-wakeup-candidate/qualification/state.json)

### 22:06：保留失败取证并重跑精确 JAR

上述首次资格检查的 WAL 轮转用例失败：观察器等 Home 业务确认后再读取 E2 原件，此时原件已被后台回收。失败现场保留的 A/B gzip 解压后均为 31 字节，SHA-256 均为 `2b948e5c87a9371f990c7c15bd76982af3311d0ee89bfbc051d7978319560587`，与之前独立物理提交核验的原摘要一致。首次资格检查按 NO-GO 保留，没有补写通过标记。

测试提交 `a5fea0a` 尝试在快照回调取证，但目标回调没有执行，单项仍失败。最终测试提交 `920d460` 改为在既有独立物理提交前缀核验处读取两侧原件，分别校验原已提交摘要后保存测试对照字节；生产代码及 JAR 完全不变。修正单项已实际通过两侧原件自动回收、gzip 逐字节一致、双节点冷启动重放及新业务真实双副本 ACK。[单项日志](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/witness-wakeup-fixture-v3-candidate/focused-rotation/test.log)

新目录完整重跑已通过 335 项安全检查、两项分区独立恢复、四项在线 LOCAL 恢复、大历史受限堆检查及四项冷启动检查，正在进入完整物理演练。仍须完成全部双向故障门禁，不能用单项结果替代资格封印，也不能据此宣称现场切换延迟已改善。[本轮完整状态](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/witness-wakeup-fixture-v3-candidate/qualification/state.json)

现役 Common 配置仍是受控混合状态：Order A 新版／轮转零，Order B 新版／256 MiB，Trade A 新版／轮转零，Trade B 原版；两位见证为已合格新版。`common-release.env` 和原启动清单暂保留升级前基准，不能将其当作当前全量版本盘点。只有所有业务节点集成和回收验收完成后，才更新整套发布清单。

## 发布门禁补充：空机安装不覆盖 Trade 业务隔离

GitHub 运行 `46866985873`（根仓 `aa2cd85`、Common `a3975e5`）已经全部成功，包含双架构镜像、AMD64／ARM64 空机安装、十个有资金租户的浏览器交易及加密安装器打包。该运行尚未包含下述离线业务隔离门禁；它的成功不解除已复现的长时运行 NO-GO，也不构成对外整体发布批准。

后续 `build-public-simulation-core.sh` 在 Trade 编译完成、镜像导出之前，对将要打包的真实 classes／依赖调用 `check_trade_dedupe_isolation.py`。失败时保存最小的合成测试计数／证明并进入原加密诊断流程，停止候选镜像及安装器产出。检查新增显式 `--java-home`，允许 Linux CI 使用同一构建 JDK；原 Mac 默认 JDK 8 行为保持。用现役不可变类和显式 JDK 的复验仍正确返回非零与 `NO_GO`，不是修复通过。[可重复复验](/Users/kong/.opentradingcore/t554-wal-reclaim-20261202/trade-dedupe-explicit-ci-jdk-2102/proof.json)

运行 `46887773462`（根仓 `4fe64ac`）已失败于 trading-core 双架构构建步骤，后续受验安装器打包未执行；尚需核对该步骤的确切失败日志，不能仅凭任务名断定失败原因。旧运行成功不覆盖这个候选的 NO-GO。
