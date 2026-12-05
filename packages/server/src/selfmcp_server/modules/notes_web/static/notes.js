// Notes file manager (ADR 0097): "select all" and drag and drop onto a folder. Both only
// fill and submit the page's own forms, so everything also works without this file.
// No wording here: texts come from the page.
(function () {
  "use strict";

  function selectAll() {
    var all = document.getElementById("select-all");
    if (!all) return;
    all.addEventListener("change", function () {
      document.querySelectorAll("input.sel").forEach(function (box) {
        box.checked = all.checked;
      });
    });
  }

  function dragAndDrop() {
    var form = document.getElementById("dnd");
    if (!form) return;
    var dragged = null;
    document.querySelectorAll("tr[data-path]").forEach(function (row) {
      row.addEventListener("dragstart", function (ev) {
        dragged = row.dataset.path;
        ev.dataTransfer.effectAllowed = "move";
        ev.dataTransfer.setData("text/plain", dragged);
      });
      row.addEventListener("dragend", function () {
        dragged = null;
      });
    });
    document.querySelectorAll("[data-folder]").forEach(function (target) {
      target.addEventListener("dragover", function (ev) {
        if (dragged === null || dragged === target.dataset.folder) return;
        ev.preventDefault();
        target.classList.add("drop");
      });
      target.addEventListener("dragleave", function () {
        target.classList.remove("drop");
      });
      target.addEventListener("drop", function (ev) {
        ev.preventDefault();
        target.classList.remove("drop");
        if (dragged === null || dragged === target.dataset.folder) return;
        // dragging a checked row moves every checked row
        var checked = Array.prototype.map.call(
          document.querySelectorAll("input.sel:checked"), function (b) { return b.value; });
        var paths = checked.indexOf(dragged) >= 0 ? checked : [dragged];
        paths = paths.filter(function (p) { return p !== target.dataset.folder; });
        form.querySelectorAll("input[name^='sel_']").forEach(function (i) { i.remove(); });
        paths.forEach(function (p, i) {
          var input = document.createElement("input");
          input.type = "hidden";
          input.name = "sel_" + i;
          input.value = p;
          form.appendChild(input);
        });
        form.elements.dest.value = target.dataset.folder;
        form.submit();
      });
    });
  }

  function init() {
    selectAll();
    dragAndDrop();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
