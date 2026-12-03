#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../frontend"
# Vercel 构建环境未必有 corepack，统一走 npm exec 拉取 pnpm（版本与 packageManager 对齐）
# --ignore-scripts 跳过 husky prepare 等本地开发脚本，避免构建环境卡住
npm exec --yes pnpm@10.14.0 -- install --frozen-lockfile --ignore-scripts
npm exec --yes pnpm@10.14.0 -- build
cd ..
rm -rf public
cp -r frontend/dist public
printf 'User-agent: *\nDisallow: /\n' > public/robots.txt
