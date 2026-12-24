/*
 * „Видеа“ in the post form: uploads a video in parts with a progress bar and
 * keeps the list (titles, removed videos) in a hidden JSON field.
 */
(() => {
    "use strict";

    const RETRIES = 5;
    const POLL_MS = 4000;
    const wait = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));
    const megabytes = (bytes) => `${(bytes / 1048576).toFixed(1).replace(".", ",")} MB`;

    const element = (tag, className, text) => {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text) node.textContent = text;
        return node;
    };

    /** The length of a video in seconds, or null when the browser cannot read it. */
    const readDuration = (file) => new Promise((resolve) => {
        const video = document.createElement("video");
        // Always as a video, whatever type the browser guessed from the file name.
        const url = URL.createObjectURL(new Blob([file], { type: "video/mp4" }));
        const finish = (value) => {
            window.clearTimeout(timer);
            URL.revokeObjectURL(url);
            resolve(Number.isFinite(value) ? value : null);
        };
        const timer = window.setTimeout(() => finish(null), 5000);
        video.preload = "metadata";
        video.onloadedmetadata = () => finish(video.duration);
        video.onerror = () => finish(null);
        video.src = url;
    });

    class UploadError extends Error {
        constructor(message, data) {
            super(message);
            this.data = data || {};
        }
    }

    const setup = (root) => {
        const input = root.querySelector('input[type="hidden"]');
        const list = root.querySelector(".ux-videos-list");
        const adder = root.querySelector(".ux-videos-add");
        const message = root.querySelector(".ux-videos-message");
        const form = input.closest("form");
        const options = input.dataset;
        const csrf = form.querySelector('[name="csrfmiddlewaretoken"]').value;
        const maxCount = Number(options.maxCount);
        const extensions = options.extensions.split(",");

        let removed = [];
        let items = []; // {id, title, state, upload}
        let queue = Promise.resolve();
        let pollTimer = null;

        const say = (text) => {
            message.textContent = text || "";
            message.hidden = !text;
        };
        const save = () => {
            input.value = JSON.stringify({
                items: items.filter((item) => item.id && !item.upload).map(({ id, title }) => ({ id, title })),
                removed,
            });
        };
        const uploading = () => items.some((item) => item.upload);

        const post = async (url, fields) => {
            const body = new FormData();
            Object.entries(fields || {}).forEach(([name, value]) => body.append(name, value));
            const response = await fetch(url, {
                method: "POST", body, headers: { "X-CSRFToken": csrf }, credentials: "same-origin",
            });
            const data = await response.json().catch(() => null);
            if (!data) {
                throw new UploadError(
                    response.redirected || response.status === 403
                        ? "Сесията е изтекла или нямате права. Влезте отново в друг раздел и опитайте пак."
                        : `Сървърът не прие видеото (грешка ${response.status}). Опитайте пак след малко.`,
                );
            }
            if (!response.ok) throw new UploadError(data.error || "Качването не успя.", data);
            return data;
        };

        const sendParts = async (item, file, start) => {
            let offset = 0;
            let failures = 0;
            while (offset < file.size) {
                if (item.cancelled) return;
                try {
                    const data = await post(start.part_url, {
                        offset, part: file.slice(offset, offset + start.part_size),
                    });
                    offset = data.received;
                    failures = 0;
                } catch (error) {
                    // The server says how much it already has: go on from there.
                    if (typeof error.data?.received === "number" && failures < RETRIES) {
                        failures += 1;
                        offset = error.data.received;
                        continue;
                    }
                    if (error instanceof UploadError || failures >= RETRIES) throw error;
                    failures += 1; // no connection: wait and send the same part again
                    item.note = "Няма връзка. Опитвам отново…";
                    render();
                    await wait(1000 * 2 ** failures);
                }
                item.note = "";
                item.percent = Math.round((offset / file.size) * 100);
                updateProgress(item);
            }
        };

        const upload = async (item, file) => {
            if (item.cancelled) return;
            let start = null;
            try {
                start = await post(options.startUrl, { name: file.name, size: file.size });
                item.id = start.id;
                await sendParts(item, file, start);
                if (item.cancelled) {
                    await post(start.cancel_url);
                    return;
                }
                item.note = "Проверка на файла…";
                render();
                item.state = await post(start.finish_url);
                item.upload = false;
                poll();
            } catch (error) {
                items = items.filter((other) => other !== item);
                say(`„${file.name}“: ${error instanceof UploadError ? error.message : "Връзката прекъсна. Проверете интернета и опитайте пак."}`);
                if (start) post(start.cancel_url).catch(() => {});
            }
            save();
            render();
        };

        const add = async (files) => {
            say("");
            for (const file of files) {
                const extension = file.name.split(".").pop().toLowerCase();
                if (items.length >= maxCount) {
                    say(`В една публикация може да има най-много ${maxCount} видеа.`);
                    break;
                }
                if (!extensions.includes(extension)) {
                    say(`„${file.name}“ не е видео. Подходящи са MP4, MOV и WebM.`);
                    continue;
                }
                if (file.size > Number(options.maxBytes)) {
                    say(`„${file.name}“ е ${megabytes(file.size)}, а ограничението е ${megabytes(Number(options.maxBytes))}.`);
                    continue;
                }
                const duration = await readDuration(file);
                if (duration !== null && duration > Number(options.maxMinutes) * 60 + 1) {
                    say(`„${file.name}“ е ${Math.ceil(duration / 60)} мин., а ограничението е ${options.maxMinutes} мин.`);
                    continue;
                }
                const item = { id: null, title: "", upload: true, percent: 0, note: "", name: file.name, size: file.size };
                items.push(item);
                queue = queue.then(() => upload(item, file)); // one at a time
            }
            render();
        };

        const poll = async () => {
            window.clearTimeout(pollTimer);
            const ids = items.filter((item) => item.id && !item.upload).map((item) => item.id);
            if (!ids.length) return;
            try {
                const response = await fetch(`${options.statusUrl}?ids=${ids.join(",")}`, { credentials: "same-origin" });
                const data = await response.json();
                items.forEach((item) => {
                    const state = data.videos.find((video) => video.id === item.id);
                    if (state) item.state = state;
                });
                render();
            } catch (_error) {
                // Shown again on the next try.
            }
            if (items.some((item) => ["queued", "processing"].includes(item.state?.status))) {
                pollTimer = window.setTimeout(poll, POLL_MS);
            }
        };

        const remove = (item) => {
            if (item.upload) {
                item.cancelled = true;
            } else if (item.saved) {
                removed.push(item.id);
                say("Видеото ще се изтрие, когато запишете публикацията.");
            } else {
                post(options.statusUrl.replace(/status\/$/, `${item.id}/cancel/`)).catch(() => {});
            }
            items = items.filter((other) => other !== item);
            save();
            render();
        };

        const retry = async (item) => {
            try {
                item.state = await post(options.statusUrl.replace(/status\/$/, `${item.id}/retry/`));
                poll();
            } catch (error) {
                say(error.message);
            }
            render();
        };

        const statusText = (item) => {
            if (item.upload) return item.note || (item.percent ? `Качва се: ${item.percent}%` : "Чака ред за качване");
            const state = item.state;
            if (!state) return "";
            if (state.status === "processing") return `Сайтът прави по-лека версия: ${state.progress}%`;
            if (state.status === "queued") return "Качено. Чака обработка.";
            if (state.status === "ready") return `Готово · ${state.original_size} → ${state.size}`;
            return state.error || state.label;
        };

        const updateProgress = (item) => {
            if (!item.bar) return;
            item.bar.value = item.upload ? item.percent : item.state?.progress || 0;
            item.text.textContent = statusText(item);
        };

        const row = (item) => {
            const node = element("li", "ux-videos-item");
            const picture = element(item.state?.url ? "a" : "span", "ux-videos-poster");
            if (item.state?.url) {
                picture.href = item.state.url;
                picture.target = "_blank";
                picture.rel = "noopener";
                picture.setAttribute("aria-label", "Отвори видеото");
            }
            if (item.state?.poster) {
                const image = element("img");
                image.src = item.state.poster;
                image.alt = "";
                picture.append(image);
            } else {
                const icon = element("span", "material-symbols-outlined", "movie");
                icon.setAttribute("aria-hidden", "true");
                picture.append(icon);
            }

            const body = element("div", "ux-videos-body");
            const name = element("strong", "", item.state?.name || item.name);
            item.text = element("small", item.state?.status === "failed" ? "ux-videos-failed" : "", statusText(item));
            item.bar = element("progress");
            item.bar.max = 100;
            item.bar.value = item.upload ? item.percent : item.state?.progress || 0;
            item.bar.hidden = !item.upload && item.state?.status !== "processing";
            item.bar.setAttribute("aria-label", "Напредък");
            const title = element("input", "ux-videos-title");
            title.type = "text";
            title.maxLength = 150;
            title.placeholder = "Заглавие под видеото (по избор)";
            title.setAttribute("aria-label", `Заглавие на „${name.textContent}“`);
            title.value = item.title;
            title.addEventListener("input", () => {
                item.title = title.value;
                save();
            });
            title.addEventListener("keydown", (event) => {
                if (event.key === "Enter") event.preventDefault();
            });
            body.append(name, item.text, item.bar, title);

            const buttons = element("div", "ux-videos-buttons");
            if (item.state?.can_retry) {
                const again = element("button", "ux-file-button", "Опитай пак");
                again.type = "button";
                again.addEventListener("click", () => retry(item));
                buttons.append(again);
            }
            if (!item.saved || options.canRemove === "true") {
                const drop = element("button", "ux-file-button", item.upload ? "Спри" : "Премахни");
                drop.type = "button";
                drop.addEventListener("click", () => remove(item));
                buttons.append(drop);
            }
            node.append(picture, body, buttons);
            return node;
        };

        const render = () => {
            // Redrawing must not take the cursor out of a title being typed.
            const active = document.activeElement;
            const typing = active?.classList.contains("ux-videos-title") && root.contains(active)
                ? { index: Array.from(list.children).indexOf(active.closest("li")), at: active.selectionStart }
                : null;
            list.replaceChildren(...items.map(row));
            adder.hidden = options.canAdd !== "true" || items.length >= maxCount;
            const again = typing && list.children[typing.index]?.querySelector(".ux-videos-title");
            if (again) {
                again.focus();
                again.setSelectionRange(typing.at, typing.at);
            }
        };

        const picker = element("input");
        // Unfold writes the file name in a text field next to every file input; there is none here.
        picker.hasChangeListener = true;
        picker.type = "file";
        picker.multiple = true;
        picker.hidden = true;
        picker.accept = `video/*,${extensions.map((extension) => `.${extension}`).join(",")}`;
        picker.addEventListener("change", () => {
            add(Array.from(picker.files));
            picker.value = "";
        });
        adder.append(picker);
        adder.querySelector("button").addEventListener("click", () => picker.click());
        ["dragenter", "dragover"].forEach((name) => adder.addEventListener(name, (event) => {
            event.preventDefault();
            adder.classList.add("ux-videos-over");
        }));
        ["dragleave", "drop"].forEach((name) => adder.addEventListener(name, (event) => {
            event.preventDefault();
            adder.classList.remove("ux-videos-over");
        }));
        adder.addEventListener("drop", (event) => add(Array.from(event.dataTransfer?.files || [])));

        form.addEventListener("submit", (event) => {
            if (!uploading()) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            say("Изчакайте видеото да се качи докрай и после запишете.");
            message.scrollIntoView({ block: "center" });
        }, true);
        window.addEventListener("beforeunload", (event) => {
            if (uploading()) event.preventDefault();
        });

        try {
            const value = JSON.parse(input.value || "{}");
            const savedIds = options.savedIds.split(",");
            removed = value.removed || [];
            items = (value.items || []).map((item) => ({ ...item, saved: savedIds.includes(String(item.id)) }));
        } catch (_error) {
            items = [];
        }
        save();
        render();
        poll();
    };

    const start = () => document.querySelectorAll("[data-ux-videos]").forEach(setup);
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
})();
