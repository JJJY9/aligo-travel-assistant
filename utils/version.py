"""应用版本号。

发布新版本时需要同步修改：
- ``pyproject.toml`` 的 ``version``
- 本文件的 ``APP_VERSION``
- ``webapp/static/index.html`` 中静态资源的 ``?v=`` 查询参数

main 分支默认是开发版本（``<下一个正式版本>.devN``），让源码构建的 wheel
与 Releases 上的正式版可区分；发布 PR 再改回正式版本并打 tag。
"""
APP_VERSION = "2.0.0.dev0"
