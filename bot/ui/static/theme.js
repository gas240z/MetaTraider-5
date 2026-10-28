/* Тема до отрисовки страницы, чтобы не мигало. Без сохранённого выбора — как в системе. */
(function () {
  var t = null;
  try { t = window.localStorage.getItem("mt_theme"); } catch (e) { t = null; }
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
})();
