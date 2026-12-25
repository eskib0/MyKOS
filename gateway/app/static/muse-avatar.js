// MyKOSMuseAvatar — Motor ligero de avatar por vídeos MP4 superpuestos (0 MB VRAM)
// Arquitectura estilo muse.ai sin parpadeos de poster ni saltos de pose:
// 1. Solo la capa base (idle) lleva atributo poster; las capas superiores jamás muestran
//    la imagen estática de pausa entre frames ni al hacer seek.
// 2. El vídeo base (idle) se mantiene reproduciendo suavemente debajo de todas las capas
//    en modo llamada ("talk"), eliminando cualquier fondo negro o salto a imagen fija.
// 3. En las pausas/comas al hablar (puerta RMS), NO se corta a otro clip con otra postura:
//    se desacelera con inercia orgánica el propio clip de habla (0.12x) hasta casi reposar,
//    y solo si hay un silencio largo entre frases (>550ms) funde suave (420ms) a escucha/reposo.
(() => {
  "use strict";

  const STYLE_ID = "mykos-muse-avatar-styles";

  function injectStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = `
      @property --mykos-avatar-hold {
        syntax: "<number>";
        inherits: false;
        initial-value: 0;
      }
      @keyframes mykos-avatar-hold {
        0% { --mykos-avatar-hold: 0; }
        to { --mykos-avatar-hold: 1; }
      }
      .mykos-avatar-slot {
        position: relative;
        display: inline-block;
        width: var(--mykos-avatar-size, 112px);
        height: var(--mykos-avatar-size, 112px);
        border-radius: 50%;
        vertical-align: middle;
        overflow: hidden;
        user-select: none;
        -webkit-user-select: none;
        -webkit-touch-callout: none;
        background: #080e1c;
        box-shadow: 0 0 0 1px rgba(122, 210, 236, 0.35), 0 8px 24px rgba(0, 0, 0, 0.45);
        transform: scale(var(--mykos-speech-breath, 1));
        transition: transform 0.14s ease-out, box-shadow 0.2s ease-out;
      }
      .mykos-avatar-media {
        position: absolute;
        inset: 0;
        width: 100%;
        height: 100%;
        object-fit: cover;
        border-radius: 50%;
        pointer-events: none;
        backface-visibility: hidden;
        -webkit-backface-visibility: hidden;
      }
      .mykos-avatar-slot[data-avatar-shape="rounded"],
      .mykos-avatar-slot[data-avatar-shape="rounded"] .mykos-avatar-media {
        border-radius: 18px;
      }
      .mykos-avatar-layer-idle {
        opacity: 1;
        z-index: 1;
      }
      .mykos-avatar-layer-listening {
        opacity: 0;
        z-index: 2;
      }
      .mykos-avatar-layer-working {
        opacity: 0;
        z-index: 3;
      }
      .mykos-avatar-layer-creating {
        opacity: 0;
        z-index: 3;
      }
      .mykos-avatar-layer-speaking {
        opacity: 0;
        z-index: 4;
      }
      .mykos-avatar-layer-celebrating {
        opacity: 0;
        z-index: 5;
      }
      .mykos-avatar-layer-waking {
        opacity: 0;
        z-index: 6;
      }
      @media (prefers-reduced-motion: no-preference) {
        .mykos-avatar-layer-listening,
        .mykos-avatar-layer-working,
        .mykos-avatar-layer-creating,
        .mykos-avatar-layer-speaking,
        .mykos-avatar-layer-celebrating,
        .mykos-avatar-layer-waking {
          transition: opacity 0.15s ease-in-out;
        }
      }
      .mykos-avatar-slot[data-avatar-state="waking"] .mykos-avatar-layer-waking {
        opacity: 1;
      }
      .mykos-avatar-slot[data-avatar-state="listening"] .mykos-avatar-layer-listening {
        opacity: 1;
      }
      .mykos-avatar-slot:hover .mykos-avatar-layer-working,
      .mykos-avatar-slot[data-avatar-pressed="on"] .mykos-avatar-layer-working,
      .mykos-avatar-slot[data-avatar-state="thinking"] .mykos-avatar-layer-working {
        opacity: 1;
      }
      .mykos-avatar-slot[data-avatar-mode="talk"]:not([data-avatar-state="thinking"]) .mykos-avatar-layer-working {
        opacity: 0 !important;
      }
      .mykos-avatar-slot[data-avatar-state="creating"] .mykos-avatar-layer-creating {
        opacity: 1;
      }
      .mykos-avatar-slot[data-avatar-state="speaking"] .mykos-avatar-layer-speaking {
        opacity: 1;
      }
      /* Solo en pausas largas entre frases (>550ms) reposa suavemente sobre listening/idle */
      .mykos-avatar-slot[data-avatar-state="speaking"][data-speech-rest="on"] .mykos-avatar-layer-speaking {
        opacity: 0;
      }
      .mykos-avatar-slot[data-avatar-state="speaking"][data-speech-rest="on"] .mykos-avatar-layer-listening {
        opacity: 1;
      }
      .mykos-avatar-slot[data-avatar-state="celebrating"] .mykos-avatar-layer-celebrating {
        opacity: 1;
      }
      .mykos-avatar-slot[data-avatar-holding="on"] {
        animation: 0.4s linear forwards mykos-avatar-hold;
      }
    `;
    document.head.appendChild(style);
  }

  function makeVideo(src, poster, className, { loop = false, preload = "none" } = {}) {
    const v = document.createElement("video");
    v.src = src;
    if (poster) v.poster = poster;
    v.className = `mykos-avatar-media ${className}`;
    v.muted = true;
    v.playsInline = true;
    v.loop = loop;
    v.preload = preload;
    v.disablePictureInPicture = true;
    v.setAttribute("aria-hidden", "true");
    v.tabIndex = -1;
    return v;
  }

  function safePlay(video) {
    if (!video) return;
    video.muted = true;
    const p = video.play();
    if (p && typeof p.catch === "function") p.catch(() => {});
  }

  function safePause(video) {
    if (!video) return;
    try { video.pause(); } catch (_) {}
  }

  function mount(container, options = {}) {
    if (!container) throw new Error("MyKOSMuseAvatar.mount requiere un contenedor DOM.");
    injectStyles();

    const opts = {
      mode: options.mode || "assistant",
      poster: options.poster || "/avatars/avatar_poster.webp",
      clips: {
        idle: options.clips?.idle || "/avatars/avatar_idle.mp4",
        waking: options.clips?.waking || null,
        listening: options.clips?.listening || null,
        working: options.clips?.working || "/avatars/avatar_working.mp4",
        creating: options.clips?.creating || null,
        speaking: options.clips?.speaking || "/avatars/avatar_speaking.mp4",
        celebrating: options.clips?.celebrating || null,
      },
      cooldownMs: typeof options.cooldownMs === "number" ? options.cooldownMs : 10000,
      loopIdle: Boolean(options.loopIdle),
      forceReducedMotion: Boolean(options.forceReducedMotion),
      onEvent: typeof options.onEvent === "function" ? options.onEvent : null,
    };

    const reduceQuery = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
    const isCoarse = Boolean(window.matchMedia && window.matchMedia("(hover: none), (pointer: coarse)").matches);

    let reducedMotion = opts.forceReducedMotion || Boolean(reduceQuery && reduceQuery.matches);
    let currentState = "idle";
    let isSuspended = false;
    let isHovered = false;
    let isPressed = false;
    let idlePlaying = false;
    let lastIdleTrigger = 0;
    let speechResting = false;
    let smoothedRate = 1.0;

    const slot = document.createElement("span");
    slot.className = "mykos-avatar-slot";
    slot.setAttribute("data-avatar-mode", opts.mode);
    slot.setAttribute("data-avatar-shape", options.shape || "circle");
    slot.setAttribute("data-avatar-state", currentState);
    if (options.size) {
      slot.style.setProperty("--mykos-avatar-size", typeof options.size === "number" ? `${options.size}px` : options.size);
    }

    let idleVideo = null;
    let wakingVideo = null;
    let listeningVideo = null;
    let workingVideo = null;
    let creatingVideo = null;
    let speakingVideo = null;
    let celebratingVideo = null;
    let staticImg = null;
    let crossfadePauseTimer = null;

    function emit(type, detail = {}) {
      opts.onEvent?.({ type, state: currentState, ...detail });
    }

    function setSpeechRestVisual(resting) {
      if (speechResting === resting) return;
      speechResting = resting;
      if (resting) {
        if (listeningVideo) safePlay(listeningVideo);
        else if (idleVideo) safePlay(idleVideo);
        slot.setAttribute("data-speech-rest", "on");
      } else {
        slot.removeAttribute("data-speech-rest");
      }
    }

    function buildMedia() {
      slot.replaceChildren();
      idleVideo = null;
      wakingVideo = null;
      listeningVideo = null;
      workingVideo = null;
      creatingVideo = null;
      speakingVideo = null;
      celebratingVideo = null;
      staticImg = null;

      if (reducedMotion) {
        staticImg = document.createElement("img");
        staticImg.src = opts.poster;
        staticImg.alt = "";
        staticImg.decoding = "async";
        staticImg.draggable = false;
        staticImg.setAttribute("aria-hidden", "true");
        staticImg.className = "mykos-avatar-media mykos-avatar-layer-idle";
        slot.appendChild(staticImg);
        emit("reduced-motion", { active: true });
        return;
      }

      if (opts.mode === "talk") {
        // IMPORTANTE: Solo idleVideo lleva `poster`. Las capas superiores NO llevan `poster`
        // para que el navegador jamás pinte la foto estática al arrancar o hacer loop.
        idleVideo = makeVideo(opts.clips.idle, opts.poster, "mykos-avatar-layer-idle", {
          loop: true,
          preload: "auto",
        });
        slot.appendChild(idleVideo);

        if (opts.clips.listening) {
          listeningVideo = makeVideo(opts.clips.listening, "", "mykos-avatar-layer-listening", {
            loop: true,
            preload: "auto",
          });
          slot.appendChild(listeningVideo);
        }

        workingVideo = makeVideo(opts.clips.working, "", "mykos-avatar-layer-working", {
          loop: true,
          preload: "auto",
        });
        slot.appendChild(workingVideo);

        if (opts.clips.creating) {
          creatingVideo = makeVideo(opts.clips.creating, "", "mykos-avatar-layer-creating", {
            loop: true,
            preload: "auto",
          });
          slot.appendChild(creatingVideo);
        }

        speakingVideo = makeVideo(opts.clips.speaking, "", "mykos-avatar-layer-speaking", {
          loop: true,
          preload: "auto",
        });
        slot.appendChild(speakingVideo);

        if (opts.clips.celebrating) {
          celebratingVideo = makeVideo(opts.clips.celebrating, "", "mykos-avatar-layer-celebrating", {
            loop: true,
            preload: "auto",
          });
          slot.appendChild(celebratingVideo);
        }

        if (opts.clips.waking) {
          wakingVideo = makeVideo(opts.clips.waking, "", "mykos-avatar-layer-waking", {
            loop: false,
            preload: "auto",
          });
          wakingVideo.addEventListener("ended", () => {
            if (currentState === "waking") {
              setState("idle");
              emit("waking-ended");
            }
          });
          slot.appendChild(wakingVideo);
        }

        idleVideo.addEventListener("canplay", () => syncPlayback());
        syncPlayback();
        return;
      }

      const shouldLoopIdle = opts.mode === "assistant" ? true : opts.loopIdle;
      idleVideo = makeVideo(opts.clips.idle, opts.poster, "mykos-avatar-layer-idle", {
        loop: shouldLoopIdle,
        preload: "auto",
      });
      workingVideo = makeVideo(opts.clips.working, "", "mykos-avatar-layer-working", {
        loop: true,
        preload: "none",
      });

      slot.appendChild(idleVideo);
      slot.appendChild(workingVideo);

      if (opts.mode === "assistant" && opts.clips.speaking) {
        speakingVideo = makeVideo(opts.clips.speaking, "", "mykos-avatar-layer-speaking", {
          loop: true,
          preload: "none",
        });
        slot.appendChild(speakingVideo);
      }

      idleVideo.addEventListener("ended", () => {
        idlePlaying = false;
        emit("idle-ended");
      });
      idleVideo.addEventListener("canplay", () => {
        if (idlePlaying || opts.mode === "assistant") {
          syncPlayback();
        }
      });

      if (opts.mode === "assistant") {
        syncPlayback();
      } else {
        triggerIdleClip(true);
      }
    }

    function triggerIdleClip(force = false) {
      if (reducedMotion || !idleVideo) return;
      const now = Date.now();
      if (!force && (idlePlaying || now - lastIdleTrigger < opts.cooldownMs)) return;
      lastIdleTrigger = now;
      idlePlaying = true;
      if (idleVideo.paused || idleVideo.ended) {
        if (idleVideo.currentTime > 0 && idleVideo.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
          idleVideo.currentTime = 0;
        }
        safePlay(idleVideo);
        emit("idle-trigger", { force });
      }
    }

    function syncPlayback() {
      if (reducedMotion) return;
      if (isSuspended) {
        if (crossfadePauseTimer) {
          clearTimeout(crossfadePauseTimer);
          crossfadePauseTimer = null;
        }
        for (const v of [idleVideo, wakingVideo, listeningVideo, workingVideo, creatingVideo, speakingVideo, celebratingVideo]) {
          safePause(v);
        }
        return;
      }

      if (opts.mode === "talk") {
        if (crossfadePauseTimer) {
          clearTimeout(crossfadePauseTimer);
          crossfadePauseTimer = null;
        }
        const all = [wakingVideo, listeningVideo, workingVideo, creatingVideo, speakingVideo, celebratingVideo];
        let active = idleVideo;
        if (currentState === "waking" && wakingVideo) {
          active = wakingVideo;
        } else if (currentState === "celebrating" && celebratingVideo) {
          active = celebratingVideo;
        } else if (currentState === "speaking") {
          active = speakingVideo;
        } else if (currentState === "creating") {
          active = creatingVideo || workingVideo;
        } else if (currentState === "thinking") {
          active = workingVideo;
        } else if (currentState === "listening" && listeningVideo) {
          active = listeningVideo;
        }

        // Mantener siempre vivo el colchón base (idleVideo) para que jamás haya huecos ni saltos a foto fija
        safePlay(idleVideo);

        if (active && active !== idleVideo) {
          // Solo rebobinar clips de disparo único (waking / celebrating).
          // NO hacer currentTime = 0 en working/speaking/listening evita que el navegador
          // vacíe el frame decodificado y muestre un flash durante el seek.
          if ((active === wakingVideo || active === celebratingVideo) && active.paused && active.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) {
            try { active.currentTime = 0; } catch (_) {}
          }
          safePlay(active);
        }

        if (currentState === "speaking" && listeningVideo) {
          safePlay(listeningVideo);
        }

        crossfadePauseTimer = setTimeout(() => {
          crossfadePauseTimer = null;
          const keepListening = currentState === "speaking" && listeningVideo;
          for (const v of all) {
            if (v && v !== active && !(keepListening && v === listeningVideo)) {
              safePause(v);
            }
          }
        }, 520);
        return;
      }

      const wantSpeaking = opts.mode === "assistant" && currentState === "speaking";
      const wantWorking = !wantSpeaking && (currentState === "thinking" || isHovered || isPressed);

      if (wantSpeaking) {
        safePlay(speakingVideo);
        safePause(workingVideo);
        if (opts.mode === "assistant") safePause(idleVideo);
      } else if (wantWorking) {
        safePlay(workingVideo);
        safePause(speakingVideo);
        if (opts.mode === "assistant") safePause(idleVideo);
      } else {
        safePause(speakingVideo);
        safePause(workingVideo);
        if (opts.mode === "assistant") {
          safePlay(idleVideo);
        }
      }
    }

    function setState(nextState) {
      const normalized = ["idle", "waking", "listening", "thinking", "creating", "speaking", "celebrating"].includes(nextState) ? nextState : "idle";
      if (normalized === currentState) return;
      currentState = normalized;
      setSpeechRestVisual(false);
      smoothedRate = 1.0;
      slot.style.setProperty("--mykos-speech-breath", "1");
      if (speakingVideo) {
        try { speakingVideo.playbackRate = 1.0; } catch (_) {}
      }
      slot.setAttribute("data-avatar-state", currentState);
      syncPlayback();
      emit("state-change", { state: currentState });
    }

    /**
     * Modulación vocal orgánica por energía RMS (0 MB VRAM):
     * - `isAudible = true`: modula playbackRate según energía de sílaba.
     * - `isAudible = false`: mantiene playbackRate a 1.0 (sin frenazo).
     */
    function setSpeechEnergy(level = 0, isAudible = true, pauseMs = 0) {
      if (reducedMotion || isSuspended || currentState !== "speaking" || !speakingVideo) return;
      const clamped = Math.max(0, Math.min(1, Number(level) || 0));

      if (isAudible && clamped > 0.025) {
        setSpeechRestVisual(false);
        safePlay(speakingVideo);
        const targetRate = 0.94 + clamped * 0.24;
        smoothedRate = smoothedRate * 0.55 + targetRate * 0.45;
        try {
          speakingVideo.playbackRate = Number(smoothedRate.toFixed(3));
        } catch (_) {}
        const scale = (1 + clamped * 0.012).toFixed(4);
        slot.style.setProperty("--mykos-speech-breath", scale);
      } else {
        // Silencio: mantener playbackRate a 1.0, sin cambiar de clip
        smoothedRate = 1.0;
        try {
          speakingVideo.playbackRate = 1.0;
        } catch (_) {}
        slot.style.setProperty("--mykos-speech-breath", "1");
      }
    }

    function setReducedMotion(flag) {
      const next = Boolean(flag);
      if (next === reducedMotion) return;
      reducedMotion = next;
      buildMedia();
    }

    const onPointerOver = () => {
      if (isCoarse) return;
      isHovered = true;
      syncPlayback();
      emit("hover-start");
    };
    const onPointerOut = () => {
      if (isCoarse) return;
      isHovered = false;
      syncPlayback();
      emit("hover-end");
    };
    const onActivity = () => {
      if (opts.mode === "rebus") triggerIdleClip(false);
    };
    const onPointerDown = () => {
      if (!isCoarse) return;
      slot.setAttribute("data-avatar-holding", "on");
    };
    const onAnimationEnd = (ev) => {
      if (ev.animationName !== "mykos-avatar-hold") return;
      slot.removeAttribute("data-avatar-holding");
      isPressed = true;
      slot.setAttribute("data-avatar-pressed", "on");
      syncPlayback();
      emit("hold-activate");
    };
    const onPointerRelease = () => {
      if (!isCoarse) return;
      slot.removeAttribute("data-avatar-holding");
      slot.removeAttribute("data-avatar-pressed");
      if (isPressed) {
        isPressed = false;
        syncPlayback();
        emit("hold-end");
      }
    };

    slot.addEventListener("pointerover", onPointerOver);
    slot.addEventListener("pointerout", onPointerOut);
    slot.addEventListener("pointerdown", onPointerDown);
    slot.addEventListener("animationend", onAnimationEnd);
    window.addEventListener("pointerup", onPointerRelease);
    window.addEventListener("pointercancel", onPointerRelease);
    if (opts.mode === "rebus") {
      window.addEventListener("pointermove", onActivity, { passive: true });
      window.addEventListener("scroll", onActivity, { passive: true });
    }

    container.appendChild(slot);
    buildMedia();

    return {
      el: slot,
      setState,
      setSpeechEnergy,
      getState: () => currentState,
      triggerIdle: () => triggerIdleClip(true),
      setReducedMotion,
      pause() {
        isSuspended = true;
        syncPlayback();
      },
      resume() {
        isSuspended = false;
        syncPlayback();
      },
      destroy() {
        if (crossfadePauseTimer) {
          clearTimeout(crossfadePauseTimer);
          crossfadePauseTimer = null;
        }
        for (const v of [idleVideo, wakingVideo, listeningVideo, workingVideo, creatingVideo, speakingVideo, celebratingVideo]) {
          safePause(v);
        }
        slot.removeEventListener("pointerover", onPointerOver);
        slot.removeEventListener("pointerout", onPointerOut);
        slot.removeEventListener("pointerdown", onPointerDown);
        slot.removeEventListener("animationend", onAnimationEnd);
        window.removeEventListener("pointerup", onPointerRelease);
        window.removeEventListener("pointercancel", onPointerRelease);
        window.removeEventListener("pointermove", onActivity);
        window.removeEventListener("scroll", onActivity);
        slot.remove();
      },
    };
  }

  window.MyKOSMuseAvatar = { mount };
})();
