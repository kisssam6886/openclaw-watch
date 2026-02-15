# OpenClaw Watch (Free Edition)

一个本地优先、免费可自部署的 OpenClaw 实时监控面板。

## 功能（当前）
- 状态真值层（gateway 可达性 + collector 上报 age）
- Cron 总览（任务规模 + 24h 成功/失败）
- 记忆健康（同步失败 + embedding 429）
- 今日 Token/成本（按浏览器本地日期统计，支持手填价格估算美元）
- 模块内 `?` 说明 + 首次引导

## 1) 在 Unraid 部署
1. 把 `openclaw-watch` 上传到 NAS（建议 `/mnt/user/appdata/openclaw-watch`）。
2. 进入 `deploy/`，复制环境文件：
   ```bash
   cp .env.example .env
   ```
3. 编辑 `.env`，设置 `WATCH_API_TOKEN`。
4. 启动：
   ```bash
   docker compose up -d --build
   ```
5. 打开：`http://NAS_IP:8888`

## 2) 在 OpenClaw 主机部署采集器
设置环境变量：
```bash
export WATCH_API_URL='http://NAS_ZEROTIER_IP:8888/api/report'
export WATCH_API_TOKEN='与你NAS一致'
export WATCH_DEVICE_ID='mac-mini-openclaw'
```

运行一次测试：
```bash
python3 collector/collector.py
```

## 3) 定时上报（每1分钟）
crontab -e 加入：
```cron
* * * * * WATCH_API_URL='http://NAS_ZEROTIER_IP:8888/api/report' WATCH_API_TOKEN='你的token' WATCH_DEVICE_ID='mac-mini-openclaw' /usr/bin/python3 /path/to/openclaw-watch/collector/collector.py >> /tmp/openclaw-watch.log 2>&1
```

## 5) 快速安装脚本
- **Unraid**: 运行 `bash install_unraid.sh` (需先上传文件)
- **Linux**: 运行 `bash install_linux.sh`

## 6) 许可证
MIT License. 免费、开源、可商用。详见 `LICENSE` 文件。
