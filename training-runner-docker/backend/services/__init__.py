"""training-runner-docker 服务子包。

子模块都是延迟导入（在被 lifecycle / event_handlers 调用时才 import），
原因：插件 sandbox 在 ``on_load`` 期间会拦截 dataclass 装饰器对类
``__dict__`` 的写入。本插件 services 模块包含 dataclass 定义（例如
``DockerRunSpec``）或导入了上层 dataclass DTO（``JobSpecForRunner`` /
``ExecHandle``），必须延迟到 sandbox 解除拦截后再加载。

参考调度器子包 ``training-core/backend/scheduler`` 中的相同模式
（见 ``training-core/backend/scheduler/__init__.py`` 的 shim 注释）。
"""
