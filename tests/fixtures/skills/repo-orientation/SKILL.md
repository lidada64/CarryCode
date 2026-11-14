---
name: repo-orientation
description: 熟悉一个陌生仓库的固定路线：先看根目录和入口，再读 README 与测试，最后列出没搞清的地方。正文要求按 references/checklist.md 逐项核对。
---

# 仓库速览

1. 用 glob 找出根目录的入口文件和测试文件，记下它们的路径。
2. 用 read_file 打开 README，记下这个项目怎么跑、怎么测。
3. 用 read_file 打开本目录下的 `references/checklist.md`，逐项核对。
4. 报告里写清：入口在哪、怎么跑、没搞清的是什么。
