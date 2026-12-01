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
