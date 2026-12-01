# TrafficBalancer

面向 Linux 服务器的终端工具箱。按选定网卡的累计 TX 和 RX 判断下行缺口，在可配置的时间窗口内限速下载。下载正文在内存中读取并丢弃，磁盘仅保存配置、任务状态和轮转日志。

## 安装和首次运行

### 一键安装

在已安装 curl、使用 systemd 的目标服务器上运行。命令会下载 v1.0.0，校验 SHA-256 后安装。

~~~bash
bash -c '
  set -euo pipefail
  tb_tmp=$(mktemp -d)
  cleanup() { rm -rf -- "$tb_tmp"; }
  trap cleanup EXIT
  cd "$tb_tmp"
  tb_release=https://github.com/ShuShengSeven/traffic-balancer/releases/download/v1.0.0
  curl -fsSLO "$tb_release/traffic-balancer-v1.0.0.tar.gz"
  curl -fsSLO "$tb_release/SHA256SUMS"
  sha256sum -c SHA256SUMS
  tar -xzf traffic-balancer-v1.0.0.tar.gz
  sudo bash ./traffic-balancer-v1.0.0/install.sh
'
~~~

### 从源码安装

在目标服务器进入源码目录后运行。

~~~bash
sudo bash install.sh
~~~

支持带 systemd、Python 3.10+、curl 8.4+、vnStat 2.x 和 iproute2 的 Linux，安装脚本以 Ubuntu 24.04 LTS 为基准。使用 apt 的系统缺少依赖时会自动安装。工具使用系统 vnStat 配置和已有数据库，新采集的网卡需要等到 vnStat 写出首个快照。

安装后运行 `sudo tb`。先从概览核对网卡，在「下载源管理」测试清华、北外、南科大预设源或添加自定义直链。用「演练」查看预估下载量和耗时。首次安装后定时关闭，可在「定时设置」中开启。

## 默认设置

| 项目 | 默认值 |
| --- | --- |
| 网卡和周期 | 默认路由网卡，从 vnStat 开始采集以来累计 |
| 触发时间 | 北京时间每天 03:00 ±30 分钟，错过当天窗口则跳过 |
| 触发条件 | 上行大于 0，且下行不到上行的 2 倍 |
| 单次目标 | 从 1:2.00 到 1:2.20 随机选取一个上下行比例 |
| 下载限制 | 单连接 100 Mbps，最多 50 GB 正文 |
| 停止时间 | 定时任务 07:30 截止，手动任务最长运行 4 小时 30 分钟 |

可在菜单切换到当日、当月或含当天的最近七个自然日。统计周期跟随系统 vnStat 的时区和月起始日设置，定时调度固定使用北京时间。任务会在每个下载块后结合网卡计数复核缺口，周期切换或计数器重置时结束。菜单显示 vnStat 快照时间，流量估算精度受采集间隔影响。

单次上限按 HTTP 正文字节计，限速为 curl 的持续传输速率。网卡统计还会计入协议开销和服务器的其他业务流量。达到单次上限、遇到源故障或到达截止时间后，剩余缺口留到下一次运行重新计算。

## 日常操作

| 命令 | 用途 |
| --- | --- |
| `sudo tb` | 查看概览并管理定时、比例、带宽、网卡和下载源 |
| `sudo tb --status` | 查看统计、下一次调度和当前进度 |
| `sudo tb --dry-run` | 预估缺口、用量和耗时 |
| `sudo tb --run` | 执行一次后台任务 |
| `sudo tb --stop` | 停止后台下载 |
| `sudo tb --history` | 查看最近 20 次执行记录 |

源测试最多接收 10 MB 正文并显示 HTTP 状态、首字节耗时和实际速率。预设源可达性以目标服务器测试结果为准。收到 403、429 或 503 的源会冷却至少 30 分钟，具体时长遵守服务端更长的 Retry-After。轮询中所有源不可用时结束任务。

支持 HTTP 和 HTTPS 直链。若服务端忽略 Range 且正文长度已知并超过剩余额度，工具会换源。长度未知的正文会在额度用完时截断。

配置位于 `/etc/traffic-balancer/config.json`，历史位于 `/var/log/traffic-balancer/history.jsonl`。重新安装会读取已有配置。卸载保留配置、任务状态、执行记录和 vnStat 数据。

~~~bash
sudo /opt/traffic-balancer/uninstall.sh
~~~

## 测试

~~~bash
python3 -B -m unittest discover -v -s tests
~~~

HTTP 集成测试使用本机回环服务。
