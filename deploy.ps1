# 一键部署：把本地仓库推到 GitHub
#
# 用法（在 etf-tracker 目录里）：
#   .\deploy.ps1 -Repo https://github.com/<你的用户名>/<仓库名>.git
#
# 前提：已经在 GitHub 上建好一个**空仓库**（不要勾 README / .gitignore / license）。
# 第一次 push 会自动弹出浏览器让你登录 GitHub（用的是 Git Credential Manager）。

param(
    [Parameter(Mandatory = $true)]
    [string]$Repo,
    [string]$Branch = "main"
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "[错误] 找不到 git，请先安装 Git for Windows 并确认 git --version 可用" -ForegroundColor Red
    exit 1
}

if (-not $Repo.EndsWith(".git")) { $Repo = $Repo.TrimEnd("/") + ".git" }

Write-Host "== 1/4 检查仓库状态 ==" -ForegroundColor Cyan
$dirty = git status --porcelain
if ($dirty) {
    Write-Host "有未提交的改动，先提交：" -ForegroundColor Yellow
    git add -A
    git commit -m "chore: 部署前提交"
} else {
    Write-Host "工作区干净"
}

Write-Host "`n== 2/4 设置远程地址 ==" -ForegroundColor Cyan
$existing = git remote get-url origin 2>$null
if ($existing) {
    Write-Host "已存在 origin（$existing），改为 $Repo"
    git remote set-url origin $Repo
} else {
    git remote add origin $Repo
}
git remote -v

Write-Host "`n== 3/4 推送 ==" -ForegroundColor Cyan
git push -u origin $Branch

Write-Host "`n== 4/4 下一步（在浏览器里）==" -ForegroundColor Cyan
$base = $Repo -replace "\.git$", "" -replace "^https://github\.com/", ""
Write-Host @"
1) 打开 https://github.com/$base/settings/pages
   Source 选 "Deploy from a branch"
   分支 $Branch，目录 / (root)，Save

2) 等 1-2 分钟，访问：
   https://$($base.Split('/')[0].ToLower()).github.io/$($base.Split('/')[1])

3) 到 https://github.com/$base/actions 点一次
   "update-data" -> "Run workflow"，验证自动更新能跑通

之后每个工作日 23:40 和 00:40（北京时间）会自动抓数并提交。
"@ -ForegroundColor Gray
