# lsr — 链路状态路由教学工具

从零实现的小型链路状态路由（OSPF 风格）实验台，用**可复现的消息重放**把几个平时被
"图总是一致的"这类假设掩盖的问题变成可观测量：

* 两个**局部故障**（各自的单向半链路）及其恢复；
* 节点消息**乱序**到达时，旧消息会不会覆盖新状态；
* 链路**只恢复一个方向**时，SPF 与转发平面各自会做什么；
* 跨域**汇总路由**是否随实际可达路径**产生与撤销**；
* 转发器视图与拓扑计算视图**分开保留**，因此黑洞、半链路、转发回环都能直接看到；
* 沿小拓扑**穷举局部更新顺序**，找出"有效路径消失"或"报文回环"的**最短序列**；
* 比较**同步替换**（原子换表）与**分步发布**（逐条撤销/安装）的**收敛代价**。

只依赖 Python 3.11 标准库。

## 快速开始

```bash
python -m lsr report            # 完整教学报告（约 20 秒）
python -m lsr topologies        # 内置拓扑
python -m lsr replay --scenario diamond --design sync --paths
python -m lsr search --scenario diamond --kind loop
python -m lsr search --scenario cross --kind lost
python -m lsr compare --scenario cross --max-orders 8
python -m lsr guard --scenario cross --link x1 r1
python -m lsr minimal --scenario diamond --design incremental
```

`python -m lsr report` 的第 7 节是自检（所有恢复都干净收敛、汇总只在实际可达时存在、
半链路从不被 SPF 转发），任何一项失败都会返回非零退出码。

## 三层模型

| 层 | 数据结构 | 含义 |
| --- | --- | --- |
| 物理事实 | `Replay.physical`（有向半链路集合） | 链路每一半的真实通断。`link_up(a,b)` 要求两个方向都在；`wire_up(a,b)` 只看 `a->b` 这一半。 |
| 拓扑计算视图 | `TopoView`（每台路由器一份） | 由它**接受**的 LSA 重建。只有当 `(a,b)` 与 `(b,a)` 两半都为 up 时，这条无向链路才进入 SPF。 |
| 转发视图 | `FwdView`（每台路由器一份） | 最后一次**安装**的路由表项（下一跳 / 出接口）。报文按它转发，而不是按当前拓扑转发。 |

`PathState.expected` 来自物理层的最短路，所以"路径消失"可以细分为：物理上就该不通
（`expected=False`，属故障本身）、物理可达但控制面还没收敛（`expected=True` 且
`status != ok`，**真正的收敛缺陷**）、以及转发经过半链路（`half_link=True`）。

## 两个故障场景

`cross_domain_two_fault()` 在 `r1,r2 | x1,x2 | y1,y2` 的跨域拓扑上：

* 中断：`r1->r2` down（r1 失去骨干链路的一半）、`x1->r1` down（x1 失去叶子上行的一半）；
* 恢复：每条链路**先恢复一个方向**——`r2->r1` 先于 `r1->r2`，`r1->x1` 先于 `x1->r1`。

因此重放过程中会真实出现"链路只恢复一半"的状态：x1 已经宣称自己到 r1 的一半可用，
但 r1 还没宣称，于是一直要到两半都到齐，SPF 才把这条链路算进去。

`diamond_single_fault()` 是回环的最小故事：A--D 失败后流量走 A--B--C；A--D 刚恢复时，
先换表的路由器把流量指向一个仍然指回来的邻居，形成瞬时转发回环。

## 视图分离如何产生可观测量

* **路由表 ≠ 拓扑**：`FwdView` 是安装结果的快照；`TopoView` 是 SPF 的输入。
  `Replay._publish` 只把两者之差写进转发平面，所以"拓扑已收敛但转发表还是旧的"、"转发表
  装了拓扑上已经没有的路由"都会留下痕跡。
* **防御旧消息**：`_is_stale` 总是丢弃完全重复的消息；`strict_versions=True` 时再按
  `(half, version)` 排序，拒绝比已接受版本更旧的 delta。`lsr guard` 演示去掉版本守卫后，
  迟到的 `down` 会覆盖较新的 `up`，整片叶子的路径随之消失。
* **汇总路由的生命周期**：边界路由器只有在**自己的视图**里还能到达本叶子的非边界成员
  时才通告 `leaf(summary)`；叶子路由器再从 ABR 收到 `default`。`summary_lifecycle()`
  逐步审计"通告状态 == 物理可达"这一不变量。
* **两种发布设计**：
  * `sync`：一个节点的整批消息处理完后**原子地**替换转发表；
  * `incremental`：每步只处理一条消息，先**撤销**所有变化的前缀（产生可观测的中途
    "withdraw" 快照），再逐条安装。

## 穷举局部更新顺序

`search_orders(topo, fault, design, kind)` 枚举**恢复事件的排列** × **节点排空顺序**
（正向、反向、每个链路的两个端点优先……），逐次重放，返回每个异常 `kind` 的见证：

| kind | 检查的观察量 |
| --- | --- |
| `lost` | 物理可达但转发失败（`expected=True, status != ok`） |
| `loop` | 转发沿下一跳成环 |
| `half-link` | 转发行进经过只有一半可用的链路 |
| `stale-summary` | 汇总仍被通告，但边界路由器物理上已无法到达叶子 |

`Witness.step` 是该缺陷**首次出现**时的局部更新序号；按 `(step, sequence)` 排序后取第一个
就是最短序列。`lsr search` 和 `lsr minimal` 都在用这个接口。顺序搜索上限为 8 个恢复事件。

## 收敛代价

`ConvergenceStats.cost()` 把一次收敛压成一个标量（越低越好）：

```
2·steps + writes + 3·summary_transitions
      + 2·lost + 3·loop + 2·half + 3·stale_summary + missing_summary
```

`lsr compare` 让两种发布设计在**同一批**事件顺序与排空顺序下重放，因此差异只来自发布
方式。在当前跨域双故障上，分步发布约为原子替换的 **2.7 倍**（平均 197 vs 73），主要
来自逐条撤销/安装带来的额外 step 与中间态丢失快照。

## 测试

```bash
python -m unittest discover -s tests
```

## 目录

```
lsr/
  model.py        拓扑、TopoView、FwdView、Dijkstra / 等代价路径
  routing.py      RIB 计算：host 路由、汇总路由、ABR 默认路由
  engine.py       重放：收件箱、泛洪、版本守卫、两种发布、顺序搜索
  scenarios.py    内置拓扑与两个故障脚本
  diagnostics.py  最短见证、代价比较、汇总生命周期审计
  cli.py          命令行入口（python -m lsr）
tests/            unittest 用例
examples/         可运行的演示脚本
```
