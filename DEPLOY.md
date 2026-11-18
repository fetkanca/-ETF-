# 发布到公网（免费路线）

整个站点只有 `index.html` 和 `data/data.json`，没有任何后端。下面这条路**不用租服务器、不用备案、不用买域名**，地址固定、自带 HTTPS、每天自动更新。

---

## 一次性准备

### 1. 安装 Git

Windows 上没装的话：

```powershell
winget install --id Git.Git -e --source winget
```

装完**关掉并重开** PowerShell（让 PATH 生效），确认 `git --version` 有输出。

### 2. 在 GitHub 建一个空仓库

新建仓库时**不要**勾选 README / .gitignore / license，要一个完全空的。

### 3. 初始化并推送

在 `etf-tracker/` 目录里执行（把最后一行换成你自己的仓库地址）：

```bash
git init -b main
git add .
git commit -m "feat: ETF 动向雷达"
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

如果第一次 push 要求登录，用 GitHub 的 **Personal Access Token** 当密码（Settings → Developer settings → Personal access tokens），或者干脆用 GitHub Desktop 图形界面操作。

### 4. 打开 Pages

仓库页 → **Settings → Pages** → Source 选 `Deploy from a branch` → 分支 `main`、目录 `/ (root)` → Save。

等 1–2 分钟，访问：

```
https://<你的用户名>.github.io/<仓库名>/
```

这个地址就是你的固定网址，可以直接发给别人。

### 5. 打开自动更新

不用做任何配置：`.github/workflows/update.yml` 已经配好了，每个工作日北京时间 **23:40** 自动抓数据并提交。

第一次想马上验证，去 **Actions → update-data → Run workflow** 手动跑一次，约 1 分钟。

> 私有仓库要注意：Actions 默认给私有仓库每月 2000 分钟免费额度，这个任务一天不到 1 分钟，够用。另外 Actions 对**连续 60 天没有任何提交**的仓库会自动停用定时任务——但这个 workflow 每天都在提交，不会触发。

---

## 之后想换自己的域名

1. 买个域名（`.com` 约 60–80 元/年）
2. 在域名服务商加一条 CNAME 记录：`etf` → `<用户名>.github.io`
3. 仓库 Settings → Pages → Custom domain 填 `etf.你的域名.com`，勾上 **Enforce HTTPS**

几分钟生效。**GitHub Pages 是境外服务，不需要 ICP 备案**；但如果你之后把站点搬到大陆服务器，域名就必须备案了。

---

## 常见问题

**Q：不用 GitHub Pages，能用别的吗？**
能。Cloudflare Pages、Vercel、Netlify 都可以，连接这个仓库即可。它们会在每次 push 时自动重新部署，所以 Actions 提交数据后站点会自动更新。国内访问 Cloudflare Pages 通常比 `github.io` 稳。

**Q：抓数能放我自己的电脑上跑吗？**
能，但那样电脑必须每天 23:40 开着，而且提交数据要手动 push。放 Actions 更省心。

**Q：仓库要公开吗？**
公开/私有都可以。公开的好处是别人能直接访问站点（Pages 对公开仓库的访问限制更少），私有仓库也能发布 Pages，但要确认你的 GitHub 计划允许。

**Q：数据会越来越大吗？**
`data.json` 现在约 550KB（937 个交易日），按 `history_limit: 1200` 封顶后大概 700KB 左右，不会无限增长。

**Q：能不能不自动更新，我手动跑？**
可以，把 `.github/workflows/update.yml` 删掉或在 GitHub 上停用这个 workflow，之后手动 `python fetch.py` + `git push`。
