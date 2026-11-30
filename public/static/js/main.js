document.addEventListener("DOMContentLoaded", function () {
    const menuButton = document.getElementById("menu-toggle");
    const menu = document.getElementById("site-menu");
    if (menuButton && menu) {
        menuButton.hidden = false;
        menu.classList.add("is-collapsible");

        function toggleMenu(open) {
            menuButton.setAttribute("aria-expanded", String(open));
            menu.classList.toggle("is-open", open);
        }

        menuButton.addEventListener("click", () => toggleMenu(menuButton.getAttribute("aria-expanded") !== "true"));
        menu.closest("nav").addEventListener("keydown", (event) => {
            if (event.key === "Escape" && menuButton.getAttribute("aria-expanded") === "true") {
                toggleMenu(false);
                menuButton.focus();
            }
        });
    }

    const moreMenu = document.querySelector(".site-more");
    if (moreMenu) {
        document.addEventListener("click", (event) => {
            if (moreMenu.open && !moreMenu.contains(event.target)) moreMenu.open = false;
        });
        moreMenu.addEventListener("keydown", (event) => {
            if (event.key !== "Escape" || !moreMenu.open) return;
            event.stopPropagation();
            moreMenu.open = false;
            moreMenu.querySelector("summary").focus();
        });
    }

    var uploadForm = document.getElementById("uploadForm");
    if (uploadForm) {
        var fileInput = document.getElementById("data-file");
        var selectedFile = document.getElementById("selected-file");
        var filePicker = document.getElementById("file-picker");
        fileInput.addEventListener("change", function () {
            var file = fileInput.files && fileInput.files[0];
            selectedFile.textContent = file ? "Siap diunggah: " + file.name : "Belum ada file dipilih";
            filePicker.classList.toggle("has-file", Boolean(file));
        });
        uploadForm.addEventListener("submit", function () {
            if (!uploadForm.reportValidity()) return;
            var button = uploadForm.querySelector('button[type="submit"]');
            button.disabled = true;
            button.textContent = "Mengunggah & menganalisis...";
        });
    }

    document.querySelectorAll(".review-form").forEach(function (reviewForm) {
        var statusField = reviewForm.querySelector('select[name="status"]');
        var noteField = reviewForm.querySelector('textarea[name="note"]');
        statusField.addEventListener("change", function () {
            noteField.required = statusField.value === "completed";
        });
    });

    var adminRole = document.getElementById("admin-role");
    var adminBranch = document.getElementById("admin-branch");
    if (adminRole && adminBranch) {
        function updateBranchField() {
            var isBranch = adminRole.value === "branch";
            adminBranch.required = isBranch;
            adminBranch.disabled = !isBranch;
            if (!isBranch) adminBranch.value = "";
        }
        adminRole.addEventListener("change", updateBranchField);
        updateBranchField();
    }
});
