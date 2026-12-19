// Small-screen navigation: the menu button toggles the nav list open.
document.addEventListener("DOMContentLoaded", function () {
    const hamburger = document.getElementById("hamburger-menu");
    const navMenu = document.getElementById("nav-menu");

    if (!hamburger || !navMenu) {
        return;
    }

    function setOpen(open) {
        hamburger.classList.toggle("active", open);
        navMenu.classList.toggle("active", open);
        hamburger.setAttribute("aria-expanded", String(open));
    }

    function isOpen() {
        return hamburger.classList.contains("active");
    }

    hamburger.addEventListener("click", function (event) {
        event.stopPropagation();
        setOpen(!isOpen());
    });

    document.addEventListener("click", function (event) {
        if (
            isOpen() &&
            !hamburger.contains(event.target) &&
            !navMenu.contains(event.target)
        ) {
            setOpen(false);
        }
    });

    document.addEventListener("keydown", function (event) {
        if (event.key === "Escape" && isOpen()) {
            setOpen(false);
            hamburger.focus();
        }
    });

    window.addEventListener("resize", function () {
        if (window.innerWidth > 860 && isOpen()) {
            setOpen(false);
        }
    });
});
