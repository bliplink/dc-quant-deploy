# Common 主快照自动归档

适用于使用 Common opaque-v2 快照的 Order 和 Trade。归档任务部署在持有 Docker 数据卷的 Linux 主机上。Mac Demo 在原 Colima 虚拟机内运行该任务。

任务压缩主节点快照目录中已被当前指针替代的快照。当前指针对应的文件、之前两份原快照以及最近一小时生成的文件均保留原样。副本快照、恢复阶段证据、WAL 和提交索引由 Common 原流程管理。

任务核对原文件、封存元数据和解压后的 SHA-256，持久化压缩件后才释放原快照。原封存元数据保留在原目录。若在写完压缩件后中断，下一次运行会重新核验压缩件后继续。归档文件的 SHA-256 以解压后的原始字节为准。压缩件在本机保留至少 48 小时，过期后仅在较新的主快照指针和原封存元数据仍可核对时清理压缩件。

## 在 Docker 数据卷所在 Linux 主机启用

在仓库根目录操作。将 `volume` 设置为当前 Common Docker 卷名。可先运行不带 `--apply` 的命令查看归档候选数量。

```sh
volume=mac-demo-20261129-005941-ready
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
