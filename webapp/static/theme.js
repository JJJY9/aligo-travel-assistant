/* 主题初始化：尽早执行，避免深浅色闪烁。
   独立文件是为了满足 Content-Security-Policy 的 script-src 'self'。 */
(function () {
  try {
    var theme = localStorage.getItem("aligo.theme");
    if (!theme) {
      theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }
    document.documentElement.dataset.theme = theme;
    // 同步 color-scheme：仅靠静态 meta 时，样式表生效前的首帧画布与
    // 滚动条会按系统偏好绘制，深色系统 + 浅色偏好会闪一帧深色
    document.documentElement.style.colorScheme = theme;
  } catch (error) {
    document.documentElement.dataset.theme = "light";
    document.documentElement.style.colorScheme = "light";
  }

  // app.js 加载失败（404 / 被代理或扩展拦截）时页面仍渲染出完整外壳，
  // 但所有事件未绑定、顶栏永远是静态「连接中」。捕获脚本加载错误并给出
  // 可操作提示；只处理 app.js 自身的 error 事件，不拦截其它错误。
  window.addEventListener(
    "error",
    function (event) {
      var target = event && event.target;
      if (!target || target.tagName !== "SCRIPT") return;
      if (!/\/static\/app\.js(\?|$)/.test(target.src || "")) return;
      var el = document.getElementById("healthText");
      if (el) el.textContent = "前端脚本加载失败，请刷新重试";
    },
    true,
  );
})();
