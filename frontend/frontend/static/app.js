// Shared behaviour for every page: toasts, keeping videos, feed refresh.

(function () {
    var toastTimer = null;

    // Show a short, non-blocking confirmation at the bottom of the screen.
    window.showToast = function (message, kind) {
        var toast = document.getElementById("toast");
        if (!toast) {
            return;
        }
        toast.textContent = message;
        toast.classList.toggle("is-error", kind === "error");
        toast.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () {
            toast.hidden = true;
        }, 3200);
    };

    // video_player.js reports chapter jumps through this name.
    window.showNotification = window.showToast;

    // Keep (or stop keeping) a video from its card, without leaving the page.
    window.toggleKeep = function (button) {
        var videoId = button.dataset.videoId;
        var keep = button.getAttribute("aria-pressed") !== "true";
        button.disabled = true;

        fetch((keep ? "/keep/" : "/unkeep/") + encodeURIComponent(videoId))
            .then(function (response) {
                if (!response.ok) {
                    throw new Error(response.statusText);
                }
                button.setAttribute("aria-pressed", String(keep));
                button.setAttribute(
                    "aria-label",
                    keep ? "Stop keeping this video" : "Keep this video",
                );
                var card = button.closest(".video");
                var shelfLife = card && card.querySelector(".shelf-life");
                if (shelfLife) {
                    if (keep) {
                        shelfLife.dataset.previous = shelfLife.textContent;
                        shelfLife.textContent = "Kept";
                    } else {
                        shelfLife.textContent =
                            shelfLife.dataset.previous || "Not kept";
                    }
                    shelfLife.classList.toggle("is-kept", keep);
                }
                showToast(
                    keep
                        ? "Kept. This video won't be removed."
                        : "No longer kept. It will be removed with the rest.",
                );
            })
            .catch(function () {
                showToast("Couldn't update this video. Try again.", "error");
            })
            .finally(function () {
                button.disabled = false;
            });
    };

    // Put a video (usually a removed one) back in the download queue.
    window.queueDownload = function (button, videoId) {
        var label = button.textContent;
        button.disabled = true;
        button.textContent = "Queueing…";
        fetch("/downloads/queue/" + encodeURIComponent(videoId), { method: "POST" })
            .then(function (response) {
                return response.json();
            })
            .then(function (data) {
                if (data && data.text) {
                    button.textContent = "Queued";
                    showToast("Queued. Follow it in Downloads.");
                    return;
                }
                throw new Error();
            })
            .catch(function () {
                button.disabled = false;
                button.textContent = label;
                showToast("Couldn't queue the download.", "error");
            });
    };

    // Ask the backend to check every channel's feed for new videos.
    window.refresh_rss = function () {
        var button = document.getElementById("rss_ref");
        if (button) {
            button.setAttribute("aria-busy", "true");
            var label = button.querySelector(".refresh-label");
            if (label) {
                label.textContent = "Checking for new videos";
            }
        }
        fetch("/refresh_rss", { method: "POST" })
            .then(function (response) {
                return response.json();
            })
            .then(function (data) {
                if (data.text === "True") {
                    window.location.reload();
                }
            })
            .catch(function () {
                if (button) {
                    button.removeAttribute("aria-busy");
                }
                showToast("Couldn't reach the server to check for videos.", "error");
            });
    };
})();
