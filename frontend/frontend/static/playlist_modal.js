// Add-to-playlist dialog shared by the watch and channel pages.
(function () {
    var modal = document.getElementById("playlistModal");
    if (!modal) {
        return;
    }
    var list = document.getElementById("playlist-list");
    var form = document.getElementById("create_playlist_form");
    var input = document.getElementById("new_playlist_name");
    var videoId = null;
    var opener = null;

    window.openPlaylistModal = function (id, trigger) {
        videoId = String(id);
        opener = trigger || document.activeElement;
        loadPlaylists();
        modal.style.display = "block";
        setTimeout(function () {
            input.focus();
        }, 50);
    };

    function close() {
        modal.style.display = "none";
        if (opener && opener.focus) {
            opener.focus();
        }
    }

    document.getElementById("closePlaylistModal").addEventListener("click", close);
    modal.addEventListener("click", function (event) {
        if (event.target === modal) {
            close();
        }
    });

    // Keep typing in the dialog away from page-wide keyboard shortcuts
    ["keydown", "keypress", "keyup"].forEach(function (type) {
        modal.addEventListener(type, function (event) {
            if (type === "keydown" && event.key === "Escape") {
                close();
            }
            event.stopPropagation();
        });
    });

    function loadPlaylists() {
        list.textContent = "Loading playlists…";
        fetch("/api/playlists")
            .then(function (response) {
                return response.json();
            })
            .then(function (data) {
                list.textContent = "";
                var playlists = data.playlists || [];
                if (!playlists.length) {
                    var empty = document.createElement("p");
                    empty.className = "hint";
                    empty.textContent =
                        "No playlists yet. Name one below to create it with this video in it.";
                    list.appendChild(empty);
                    return;
                }
                var choices = document.createElement("div");
                choices.className = "playlist-choices";
                playlists.forEach(function (playlist) {
                    var button = document.createElement("button");
                    button.type = "button";
                    button.className = "btn";
                    button.textContent = playlist.name;
                    button.title = playlist.name;
                    button.addEventListener("click", function () {
                        addToPlaylist(playlist.name);
                    });
                    choices.appendChild(button);
                });
                list.appendChild(choices);
            })
            .catch(function () {
                list.textContent =
                    "Couldn't load your playlists. You can still create a new one below.";
            });
    }

    function addToPlaylist(name) {
        var body = new FormData();
        body.append("video_id", videoId);
        fetch("/playlist/" + encodeURIComponent(name) + "/add_video", {
            method: "POST",
            body: body,
        })
            .then(function (response) {
                return response.json().then(function (data) {
                    return { ok: response.ok, data: data };
                });
            })
            .then(function (result) {
                if (result.ok) {
                    showToast("Added to " + name + ".");
                    close();
                } else {
                    showToast(result.data.text || "Couldn't add the video.", "error");
                }
            })
            .catch(function () {
                showToast("Couldn't add the video to " + name + ".", "error");
            });
    }

    form.addEventListener("submit", function (event) {
        event.preventDefault();
        var name = input.value.trim();
        if (!name) {
            input.focus();
            return;
        }
        var body = new FormData();
        body.append("playlist_name", name);
        fetch("/playlist/create", { method: "POST", body: body })
            .then(function (response) {
                return response.json().then(function (data) {
                    return { ok: response.ok, data: data };
                });
            })
            .then(function (result) {
                if (result.ok) {
                    input.value = "";
                    addToPlaylist(name);
                } else {
                    showToast(result.data.text || "Couldn't create the playlist.", "error");
                }
            })
            .catch(function () {
                showToast("Couldn't create the playlist.", "error");
            });
    });
})();
