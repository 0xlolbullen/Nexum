// Small progressive enhancements; the pages work without JavaScript.
document.addEventListener("click", function (event) {
  var el = event.target.closest("[data-print]");
  if (el) { event.preventDefault(); window.print(); }
});
document.addEventListener("submit", function (event) {
  var form = event.target;
  var message = form.getAttribute("data-confirm");
  if (message && !window.confirm(message)) { event.preventDefault(); }
});
document.addEventListener("change", function (event) {
  var el = event.target;
  if (el.hasAttribute("data-autosubmit") && el.form) { el.form.submit(); }
});

// Rule builder: add/remove condition and action rows; swap parameter fields per action type.
function builderNextIndex(container) {
  var max = -1;
  container.querySelectorAll("[data-row]").forEach(function (row) {
    max = Math.max(max, parseInt(row.getAttribute("data-index"), 10) || 0);
  });
  return max + 1;
}
function builderRenderParams(select) {
  var row = select.closest("[data-row]");
  var fieldset = select.closest("[data-builder]");
  var target = row.querySelector("[data-params]");
  if (!row || !fieldset || !target) { return; }
  var template = fieldset.querySelector('template[data-params-template="' + select.value + '"]');
  var index = row.getAttribute("data-index");
  target.innerHTML = template ? template.innerHTML.replace(/__INDEX__/g, index) : "";
}
document.addEventListener("click", function (event) {
  var add = event.target.closest("[data-add-row]");
  if (add) {
    var fieldset = add.closest("[data-builder]");
    var container = fieldset.querySelector("[data-rows]");
    var template = fieldset.querySelector("template[data-row-template]");
    var index = builderNextIndex(container);
    var holder = document.createElement("div");
    holder.innerHTML = template.innerHTML.replace(/__INDEX__/g, index).trim();
    var row = holder.firstElementChild;
    container.appendChild(row);
    var select = row.querySelector("[data-action-type]");
    if (select) { builderRenderParams(select); }
    var first = row.querySelector("input, select");
    if (first) { first.focus(); }
  }
  var remove = event.target.closest("[data-remove-row]");
  if (remove) { remove.closest("[data-row]").remove(); }
});
document.addEventListener("change", function (event) {
  if (event.target.hasAttribute("data-action-type")) { builderRenderParams(event.target); }
});
