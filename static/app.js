const state = {
  tab: "for_you",
  platform: "all",
  view: "feed",
  search: "",
  premiumActive: false,
  videos: [],
  creators: [],
  channels: [],
  activeCommentVideoId: null,
  reelLoops: new Map(),
};

const els = {
  videoFeed: document.getElementById("videoFeed"),
  creatorsList: document.getElementById("creatorsList"),
  feedView: document.getElementById("feedView"),
  premiumHeroCard: document.getElementById("premiumHeroCard"),
  pollsList: document.getElementById("pollsList"),
  accessView: document.getElementById("accessView"),
  settingsView: document.getElementById("settingsView"),
  activeMembershipsList: document.getElementById("activeMembershipsList"),
  membershipSummaryBadge: document.getElementById("membershipSummaryBadge"),
  membershipPlansGrid: document.getElementById("membershipPlansGrid"),
  joinMembershipModal: document.getElementById("joinMembershipModal"),
  joinModalTitle: document.getElementById("joinModalTitle"),
  joinModalSubtitle: document.getElementById("joinModalSubtitle"),
  joinModalPlans: document.getElementById("joinModalPlans"),
  closeJoinModalBtn: document.getElementById("closeJoinModalBtn"),
  themeDarkBtn: document.getElementById("themeDarkBtn"),
  themeLightBtn: document.getElementById("themeLightBtn"),
  feedTitle: document.getElementById("feedTitle"),
  searchInput: document.getElementById("searchInput"),
  commentDrawer: document.getElementById("commentDrawer"),
  drawerTitle: document.getElementById("drawerTitle"),
  commentsList: document.getElementById("commentsList"),
  commentEmojiBar: document.getElementById("commentEmojiBar"),
  commentForm: document.getElementById("commentForm"),
  commentInput: document.getElementById("commentInput"),
  closeDrawerBtn: document.getElementById("closeDrawerBtn"),
  uploadModal: document.getElementById("uploadModal"),
  openUploadBtn: document.getElementById("openUploadBtn"),
  linksToggleBtn: document.getElementById("linksToggleBtn"),
  linksPopover: document.getElementById("linksPopover"),
  closeLinksBtn: document.getElementById("closeLinksBtn"),
  closeModalBtn: document.getElementById("closeModalBtn"),
  uploadForm: document.getElementById("uploadForm"),
  embedForm: document.getElementById("embedForm"),
  channelsPanel: document.getElementById("channelsPanel"),
  channelAddForm: document.getElementById("channelAddForm"),
  channelsList: document.getElementById("channelsList"),
  webhookForm: document.getElementById("webhookForm"),
  uploadStatus: document.getElementById("uploadStatus"),
  embedStatus: document.getElementById("embedStatus"),
  channelStatus: document.getElementById("channelStatus"),
  webhookStatus: document.getElementById("webhookStatus"),
  syncNowBtn: document.getElementById("syncNowBtn"),
  autoSyncToggle: document.getElementById("autoSyncToggle"),
  accessContent: document.getElementById("accessContent"),
  webhookEventsList: document.getElementById("webhookEventsList"),
  refreshWebhooksBtn: document.getElementById("refreshWebhooksBtn"),
  toast: document.getElementById("toast"),
};

function showToast(message) {
  els.toast.textContent = message;
  els.toast.classList.remove("hidden");
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => els.toast.classList.add("hidden"), 2600);
}

function formatCount(n) {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

async function api(url, options = {}) {
  const res = await fetch(url, options);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}

function clearReelLoops() {
  for (const loop of state.reelLoops.values()) {
    cancelAnimationFrame(loop.raf);
  }
  state.reelLoops.clear();
  if (state.watchObserver) {
    state.watchObserver.disconnect();
  }
}

const activeWatchStart = new Map();
let isAppendingFeed = false;

function sendFeedSignal(videoId, watchSec, event) {
  fetch("/api/feed/signal", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ video_id: videoId, watch_sec: watchSec, event }),
  }).catch(() => {});
}

function observeFeedCards() {
  if (!("IntersectionObserver" in window)) return;
  state.watchObserver = new IntersectionObserver(
    (entries) => {
      const now = performance.now();
      for (const entry of entries) {
        const videoId = entry.target.dataset.videoId;
        if (!videoId) continue;
        if (entry.isIntersecting && entry.intersectionRatio >= 0.55) {
          if (!activeWatchStart.has(videoId)) {
            activeWatchStart.set(videoId, now);
          }
        } else if (!entry.isIntersecting || entry.intersectionRatio < 0.25) {
          const started = activeWatchStart.get(videoId);
          if (started !== undefined) {
            activeWatchStart.delete(videoId);
            const watchSec = (now - started) / 1000;
            const evt = watchSec < 2.0 ? "skip" : watchSec >= 5.0 ? "complete" : "view";
            sendFeedSignal(videoId, Number(watchSec.toFixed(2)), evt);
          }
        }
      }
    },
    { root: els.videoFeed, threshold: [0.2, 0.55, 0.85] }
  );

  els.videoFeed.querySelectorAll(".video-card-wrap").forEach((card) => {
    state.watchObserver.observe(card);
  });
}

async function appendRecommendedBatch() {
  if (isAppendingFeed || state.view !== "feed" || state.videos.length === 0) return;
  isAppendingFeed = true;
  try {
    const params = new URLSearchParams({ tab: state.tab, platform: state.platform, q: state.search });
    const data = await api(`/api/feed?${params.toString()}`);
    if (data.videos && data.videos.length > 0) {
      const nextCards = data.videos.slice(0, 3);
      renderFeed(nextCards, true);
    }
  } catch (_) {
  } finally {
    isAppendingFeed = false;
  }
}

els.videoFeed.addEventListener("scroll", () => {
  if (els.videoFeed.scrollTop + els.videoFeed.clientHeight >= els.videoFeed.scrollHeight - 260) {
    appendRecommendedBatch();
  }
});

async function loadFeed() {
  const params = new URLSearchParams({ tab: state.tab, platform: state.platform, q: state.search });
  const data = await api(`/api/feed?${params.toString()}`);
  state.videos = data.videos;
  state.creators = data.creators;
  state.premiumActive = Boolean(data.premium_active);
  renderCreators();
  renderFeed(state.videos, false);
}

function renderCreators() {
  els.creatorsList.innerHTML = "";
  for (const c of state.creators) {
    const row = document.createElement("div");
    row.className = "creator-row";
    row.innerHTML = `
      <div class="creator-meta">
        <span class="avatar-dot" style="background: ${c.avatar_color}">${c.display_name[0]}</span>
        <div class="creator-names">
          <div class="creator-handle">@${c.username} ${c.member_tier && c.member_tier !== "free" ? `<span class="member-badge-pill">${c.member_tier === "vip" ? "👑 VIP" : "💎 Fan"}</span>` : ""}</div>
          <div class="creator-followers">${formatCount(c.follower_count)} followers</div>
        </div>
      </div>
      <button class="follow-mini-btn ${c.is_following ? "following" : ""}" data-creator-id="${c.id}">
        ${c.is_following ? "Following" : "Follow"}
      </button>
    `;
    row.querySelector("button").addEventListener("click", () => toggleFollow(c.id));
    els.creatorsList.appendChild(row);
  }
}

function startCanvasReel(canvas, video, frameEl, progressEl) {
  const ctx = canvas.getContext("2d");
  const [c1, c2] = (video.theme_palette || "#fe2c55,#25f4ee").split(",");
  const loopState = { paused: false, elapsed: 0, lastTs: performance.now(), raf: 0 };

  const particles = Array.from({ length: 22 }, (_, i) => ({
    x: (i * 43) % canvas.width,
    y: (i * 71) % canvas.height,
    r: 2 + (i % 5),
    speed: 0.4 + (i % 4) * 0.25,
  }));

  function draw(now) {
    const dt = (now - loopState.lastTs) / 1000;
    loopState.lastTs = now;
    if (!loopState.paused) {
      loopState.elapsed += dt;
    }

    const duration = video.duration_sec || 15;
    const progress = (loopState.elapsed % duration) / duration;
    progressEl.style.width = `${(progress * 100).toFixed(1)}%`;

    const grad = ctx.createLinearGradient(0, 0, canvas.width, canvas.height);
    grad.addColorStop(0, "#101018");
    grad.addColorStop(0.55, c1 + "55");
    grad.addColorStop(1, c2 + "44");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, canvas.width, canvas.height);

    // Kinetic rings
    const pulse = 70 + Math.sin(loopState.elapsed * 3.2) * 18;
    ctx.strokeStyle = c2;
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.arc(canvas.width / 2, canvas.height * 0.42, pulse, 0, Math.PI * 2);
    ctx.stroke();

    ctx.strokeStyle = c1;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(canvas.width / 2, canvas.height * 0.42, pulse + 24, 0, Math.PI * 2);
    ctx.stroke();

    // Floating particles
    ctx.fillStyle = "rgba(255,255,255,0.65)";
    for (const p of particles) {
      if (!loopState.paused) {
        p.y = (p.y - p.speed * 1.4 + canvas.height) % canvas.height;
      }
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fill();
    }

    // Center equalizer bars
    const barCount = 16;
    const startX = canvas.width / 2 - (barCount * 10) / 2;
    for (let i = 0; i < barCount; i++) {
      const h = 14 + Math.abs(Math.sin(loopState.elapsed * 4.5 + i * 0.6)) * 52;
      ctx.fillStyle = i % 2 === 0 ? c1 : c2;
      ctx.fillRect(startX + i * 10, canvas.height * 0.42 - h / 2, 6, h);
    }

    loopState.raf = requestAnimationFrame(draw);
  }

  frameEl.addEventListener("click", () => {
    loopState.paused = !loopState.paused;
    frameEl.classList.toggle("paused", loopState.paused);
  });

  loopState.raf = requestAnimationFrame(draw);
  state.reelLoops.set(video.id, loopState);
}

function renderFeed(videosToRender = state.videos, append = false) {
  if (!append) {
    clearReelLoops();
    activeWatchStart.clear();
    els.videoFeed.innerHTML = "";
  }

  if (videosToRender.length === 0 && !append) {
    els.videoFeed.innerHTML = `
      <div class="empty-state">
        <h3>No videos in this feed yet</h3>
        <p style="margin-top:8px;">Switch tabs, clear your search, or click Upload / Sync to publish a new video.</p>
      </div>
    `;
    return;
  }

  for (const video of videosToRender) {
    const wrap = document.createElement("article");
    wrap.className = "video-card-wrap";
    wrap.dataset.videoId = video.id;

    const frame = document.createElement("div");
    frame.className = "phone-frame";

    let reelCanvas = null;
    if (video.locked) {
      const canvas = document.createElement("canvas");
      canvas.width = 390;
      canvas.height = 690;
      frame.appendChild(canvas);
      reelCanvas = canvas;

      const lockOverlay = document.createElement("div");
      lockOverlay.className = "paywall-overlay";
      const tierLabel = video.required_tier === "vip" ? "👑 VIP Backstage" : "💎 Fan Club";
      lockOverlay.innerHTML = `
        <div class="yt-members-card">
          <div class="paywall-lock-icon">💎</div>
          <span class="paywall-tier-pill">Members-only · ${tierLabel}</span>
          <div class="paywall-desc">
            Available to <strong>@${escapeHtml(video.creator.username)}</strong> channel members on ${tierLabel}.
          </div>
          <button class="yt-join-cta" type="button">Join this channel</button>
        </div>
      `;
      lockOverlay.querySelector("button").addEventListener("click", (e) => {
        e.stopPropagation();
        openJoinMembershipModal(video.creator);
      });
      frame.appendChild(lockOverlay);
    } else if (video.video_url) {
      const vidEl = document.createElement("video");
      vidEl.src = video.video_url;
      vidEl.loop = true;
      vidEl.playsInline = true;
      vidEl.setAttribute("playsinline", "");
      vidEl.setAttribute("webkit-playsinline", "true");
      vidEl.muted = true;
      vidEl.autoplay = true;
      frame.appendChild(vidEl);
      frame.addEventListener("click", () => {
        if (vidEl.paused) {
          vidEl.play();
          frame.classList.remove("paused");
        } else {
          vidEl.pause();
          frame.classList.add("paused");
        }
      });
    } else if (video.source_type === "embed" && video.embed_link) {
      const iframe = document.createElement("iframe");
      iframe.src = video.embed_link;
      iframe.allow = "accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture";
      iframe.allowFullscreen = true;
      iframe.loading = "lazy";
      frame.appendChild(iframe);
    } else {
      const canvas = document.createElement("canvas");
      canvas.width = 390;
      canvas.height = 690;
      frame.appendChild(canvas);
      reelCanvas = canvas;
    }

    const chipContent = video.locked
      ? `<img class="chip-logo" src="/logo.svg" alt="CoClip" /><span>Members only</span>`
      : video.is_exclusive
        ? `<img class="chip-logo" src="/logo.svg" alt="CoClip" /><span>Member perk</span>`
        : video.source_type === "embed" && video.platform === "youtube"
          ? `<svg class="chip-logo" viewBox="0 0 24 24" aria-label="YouTube"><path d="M23.5 6.2a3 3 0 0 0-2.1-2.1C19.5 3.5 12 3.5 12 3.5s-7.5 0-9.4.6A3 3 0 0 0 .5 6.2C0 8.1 0 12 0 12s0 3.9.5 5.8a3 3 0 0 0 2.1 2.1c1.9.6 9.4.6 9.4.6s7.5 0 9.4-.6a3 3 0 0 0 2.1-2.1c.5-1.9.5-5.8.5-5.8s0-3.9-.5-5.8Z" fill="#FF0000" /><path d="M9.6 15.6V8.4L15.8 12l-6.2 3.6Z" fill="#FFFFFF" /></svg>`
          : video.source_type === "embed" && video.platform === "instagram"
            ? `<svg class="chip-logo" viewBox="0 0 24 24" aria-label="Instagram"><rect width="24" height="24" rx="6" fill="#DD2A7B" /><rect x="4.5" y="4.5" width="15" height="15" rx="4.5" fill="none" stroke="#FFFFFF" stroke-width="1.8" /><circle cx="12" cy="12" r="3.6" fill="none" stroke="#FFFFFF" stroke-width="1.8" /><circle cx="16.7" cy="7.3" r="1.1" fill="#FFFFFF" /></svg>`
            : video.source_type === "embed" && video.platform === "facebook"
              ? `<svg class="chip-logo" viewBox="0 0 24 24" aria-label="Facebook"><circle cx="12" cy="12" r="11" fill="#1877F2" /><path d="M15.4 15.3l.5-3.2h-3.1V10c0-.9.4-1.7 1.8-1.7H16V5.6s-1.2-.2-2.4-.2c-2.5 0-4.1 1.5-4.1 4.2v2.5H6.8v3.2h2.7V23a11.3 11.3 0 0 0 3.3 0v-7.7h2.6Z" fill="#FFFFFF" /></svg>`
              : `<img class="chip-logo" src="/logo.svg" alt="CoClip" />`;
    const chipTitle = video.source_type === "embed" ? video.platform : "CoClip";
    const chipClass = video.is_exclusive ? "source-chip exclusive-chip" : "source-chip";
    const externalLinkHtml =
      !video.locked && video.source_type === "embed" && video.share_url
        ? `<a class="open-external-chip" href="${escapeHtml(video.share_url)}" target="_blank" rel="noopener noreferrer">Open ↗</a>`
        : "";
    const isSelf = video.creator.id === "user_viewer_1";
    const isMember = video.creator.member_tier && video.creator.member_tier !== "free";
    frame.insertAdjacentHTML(
      "beforeend",
      `
      <span class="${chipClass}" title="${escapeHtml(chipTitle)}">${chipContent}</span>
      ${externalLinkHtml}
      <div class="play-indicator">▶</div>
      <div class="video-overlay">
        <div class="yt-creator-row">
          <span class="avatar-dot yt-mini-avatar" style="background:${video.creator.avatar_color}">${video.creator.display_name[0]}</span>
          <span class="video-creator">@${video.creator.username}</span>
          ${
            !isSelf
              ? `<button class="yt-sub-btn ${video.creator.is_following ? "subscribed" : ""}" data-inline-follow="${video.creator.id}" type="button">
                  ${video.creator.is_following ? "Subscribed" : "Subscribe"}
                </button>`
              : ""
          }
          ${
            !isSelf
              ? `<button class="yt-join-btn ${isMember ? "joined" : ""}" data-inline-join="${video.creator.id}" type="button">
                  ${isMember ? (video.creator.member_tier === "vip" ? "👑 VIP" : "💎 Joined") : "Join"}
                </button>`
              : ""
          }
        </div>
        <div class="video-title">${escapeHtml(video.title)}</div>
        <div class="video-desc">${escapeHtml(video.description)}</div>
        <div class="video-tags">${escapeHtml(video.hashtags)}</div>
        <div class="video-music">♪ ${escapeHtml(video.music_title)}</div>
      </div>
      <div class="progress-track"><div class="progress-fill"></div></div>
      `
    );

    const inlineFollow = frame.querySelector("[data-inline-follow]");
    if (inlineFollow) {
      inlineFollow.addEventListener("click", (e) => {
        e.stopPropagation();
        toggleFollow(video.creator.id);
      });
    }
    const inlineJoin = frame.querySelector("[data-inline-join]");
    if (inlineJoin) {
      inlineJoin.addEventListener("click", (e) => {
        e.stopPropagation();
        openJoinMembershipModal(video.creator);
      });
    }

    if (reelCanvas) {
      startCanvasReel(reelCanvas, video, frame, frame.querySelector(".progress-fill"));
    } else if (!video.locked && video.video_url) {
      const vidEl = frame.querySelector("video");
      const fill = frame.querySelector(".progress-fill");
      vidEl.addEventListener("timeupdate", () => {
        if (vidEl.duration) {
          fill.style.width = `${((vidEl.currentTime / vidEl.duration) * 100).toFixed(1)}%`;
        }
      });
    }

    const rail = document.createElement("div");
    rail.className = "action-rail";
    rail.innerHTML = `
      <button class="rail-btn ${video.is_liked ? "liked" : ""}" data-action="like" title="Like">
        <span class="rail-circle">👍</span>
        <span class="rail-count">${formatCount(video.like_count)}</span>
      </button>
      <button class="rail-btn" data-action="comment" title="Comments">
        <span class="rail-circle">💬</span>
        <span class="rail-count">${formatCount(video.comment_count)}</span>
      </button>
      <button class="rail-btn" data-action="share" title="Share">
        <span class="rail-circle">↗️</span>
        <span class="rail-count">${formatCount(video.share_count)}</span>
      </button>
      <button class="rail-btn" data-action="download" title="Offline Download (CoClip Premium)">
        <span class="rail-circle">⬇️</span>
        <span class="rail-count">${state.premiumActive ? "Save" : "Pro"}</span>
      </button>
      <div class="yt-sound-tile" style="background: linear-gradient(135deg, ${video.creator.avatar_color}, #181822)" title="${escapeHtml(video.music_title)}">
        <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
          <rect x="4" y="10" width="3" height="8" rx="1.5" fill="#ffffff" />
          <rect x="9" y="5" width="3" height="13" rx="1.5" fill="#ffffff" />
          <rect x="14" y="8" width="3" height="10" rx="1.5" fill="#ffffff" />
          <rect x="19" y="11" width="3" height="7" rx="1.5" fill="#ffffff" />
        </svg>
      </div>
    `;

    rail.querySelector('[data-action="like"]').addEventListener("click", () => toggleLike(video.id));
    rail.querySelector('[data-action="comment"]').addEventListener("click", () => openComments(video));
    rail.querySelector('[data-action="share"]').addEventListener("click", () => shareVideo(video.id));
    rail.querySelector('[data-action="download"]').addEventListener("click", () => handleDownloadPerk(video));

    wrap.appendChild(frame);
    wrap.appendChild(rail);
    els.videoFeed.appendChild(wrap);
    if (state.watchObserver) {
      state.watchObserver.observe(wrap);
    }
  }
  if (!append) {
    observeFeedCards();
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;");
}

async function toggleLike(videoId) {
  const res = await api(`/api/videos/${videoId}/like`, { method: "POST" });
  const target = state.videos.find((v) => v.id === videoId);
  if (target) {
    target.is_liked = res.is_liked;
    target.like_count = res.like_count;
  }
  const wrap = els.videoFeed.querySelector(`[data-video-id="${videoId}"]`);
  if (wrap) {
    const btn = wrap.querySelector('[data-action="like"]');
    btn.classList.toggle("liked", res.is_liked);
    btn.querySelector(".rail-count").textContent = formatCount(res.like_count);
  }
}

async function toggleFollow(creatorId) {
  const res = await api(`/api/creators/${creatorId}/follow`, { method: "POST" });
  showToast(res.is_following ? "Added to Following feed" : "Unfollowed creator");
  await loadFeed();
}

async function shareVideo(videoId) {
  const res = await api(`/api/videos/${videoId}/share`, { method: "POST" });
  const wrap = els.videoFeed.querySelector(`[data-video-id="${videoId}"]`);
  if (wrap) {
    wrap.querySelector('[data-action="share"] .rail-count').textContent = formatCount(res.share_count);
  }
  if (navigator.clipboard) {
    navigator.clipboard.writeText(res.share_url).catch(() => {});
  }
  showToast(`Share link copied: ${res.share_url}`);
}

async function openComments(video) {
  state.activeCommentVideoId = video.id;
  els.drawerTitle.textContent = `Comments · @${video.creator.username}`;
  els.commentDrawer.classList.remove("hidden");
  await refreshComments(video.id);
}

function handleDownloadPerk(video) {
  if (!state.premiumActive) {
    showToast("Offline downloads require CoClip Premium — open ⚙️ Settings to activate!");
    return;
  }
  if (video.locked) {
    showToast("Join this creator's membership first to unlock & download.");
    return;
  }
  if (video.video_url) {
    const a = document.createElement("a");
    a.href = video.video_url;
    a.download = `${video.id}.mp4`;
    a.click();
    showToast("Downloading video offline (CoClip Premium)");
  } else {
    showToast("Saved clip metadata to offline queue (CoClip Premium)");
  }
}

async function refreshComments(videoId) {
  const data = await api(`/api/videos/${videoId}/comments`);
  els.commentsList.innerHTML = "";
  if (data.unlocked_emojis && data.unlocked_emojis.length > 0) {
    els.commentEmojiBar.classList.remove("hidden");
    els.commentEmojiBar.innerHTML = `<span style="font-size:11px;color:var(--muted);">Member Emojis:</span>`;
    for (const em of data.unlocked_emojis) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "emoji-chip";
      chip.textContent = em;
      chip.addEventListener("click", () => {
        els.commentInput.value += em;
        els.commentInput.focus();
      });
      els.commentEmojiBar.appendChild(chip);
    }
  } else {
    els.commentEmojiBar.classList.add("hidden");
    els.commentEmojiBar.innerHTML = "";
  }

  if (data.comments.length === 0) {
    els.commentsList.innerHTML = `<p style="color: var(--muted); font-size: 13px;">No comments yet. Be the first!</p>`;
    return;
  }
  for (const c of data.comments) {
    const item = document.createElement("div");
    item.className = "comment-item";
    const badgeHtml = c.badge_label ? ` <span class="member-badge-pill">${escapeHtml(c.badge_label)}</span>` : "";
    item.innerHTML = `
      <div class="comment-author">${escapeHtml(c.author_name)}${badgeHtml}</div>
      <div class="comment-text">${escapeHtml(c.text)}</div>
    `;
    els.commentsList.appendChild(item);
  }
}

async function loadAccessGuide() {
  const [reqData, whData] = await Promise.all([api("/api/access-requirements"), api("/api/webhooks")]);

  const cards = reqData.products
    .map(
      (p) => `
      <div class="access-card">
        <h3>${escapeHtml(p.name)}</h3>
        <p>${escapeHtml(p.purpose)}</p>
        ${
          p.scopes
            ? `<div class="pill-list">${p.scopes.map((s) => `<span class="scope-pill">${escapeHtml(s)}</span>`).join("")}</div>`
            : ""
        }
        ${
          p.credentials
            ? `<ul>${p.credentials.map((c) => `<li>${escapeHtml(c)}</li>`).join("")}</ul>`
            : ""
        }
        ${
          p.notes
            ? `<ul>${p.notes.map((n) => `<li>${escapeHtml(n)}</li>`).join("")}</ul>`
            : ""
        }
      </div>
    `
    )
    .join("");

  const limitsCard = `
    <div class="access-card">
      <h3 style="color: var(--pink);">Platform & Policy Limits</h3>
      <p>Developer Portal: ${escapeHtml(reqData.portal)}</p>
      <ul>${reqData.hard_limits.map((l) => `<li>${escapeHtml(l)}</li>`).join("")}</ul>
    </div>
  `;

  els.accessContent.innerHTML = cards + limitsCard;
  els.webhookEventsList.innerHTML = whData.events
    .map(
      (ev) => `
      <div class="webhook-event-row">
        [${escapeHtml(ev.status.toUpperCase())}] ${escapeHtml(ev.event_type)} (${escapeHtml(ev.id)}) → ${escapeHtml(
        JSON.stringify(ev.payload)
      )}
      </div>
    `
    )
    .join("");
}

function applyTheme(theme, notify = false) {
  const mode = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", mode);
  const metaTheme = document.getElementById("themeColorMeta");
  if (metaTheme) {
    metaTheme.setAttribute("content", mode === "light" ? "#f4f6fa" : "#0b0b0f");
  }
  try {
    localStorage.setItem("coclip_theme", mode);
  } catch (_) {}
  if (els.themeDarkBtn && els.themeLightBtn) {
    els.themeDarkBtn.classList.toggle("active", mode === "dark");
    els.themeLightBtn.classList.toggle("active", mode === "light");
  }
  if (notify) {
    showToast(mode === "light" ? "Switched to Light Mode" : "Switched to Dark Mode");
  }
}

applyTheme(localStorage.getItem("coclip_theme") || "dark");

if (els.themeDarkBtn) {
  els.themeDarkBtn.addEventListener("click", () => applyTheme("dark", true));
}
if (els.themeLightBtn) {
  els.themeLightBtn.addEventListener("click", () => applyTheme("light", true));
}

function formatPrice(cents) {
  return `$${(cents / 100).toFixed(2)}`;
}

async function subscribeToPlan(planId, creatorUsername) {
  const res = await api("/api/memberships/subscribe", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ plan_id: planId }),
  });
  showToast(`Joined @${creatorUsername} (${res.plan_name})! Exclusive content unlocked.`);
  els.joinMembershipModal.classList.add("hidden");
  if (state.view === "settings") await loadMembershipsView();
  await loadFeed();
}

async function cancelMembership(creatorId, creatorUsername) {
  await api("/api/memberships/cancel", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ creator_id: creatorId }),
  });
  showToast(`Cancelled membership for @${creatorUsername}`);
  await loadMembershipsView();
  await loadFeed();
}

async function openJoinMembershipModal(creator) {
  const data = await api(`/api/memberships?creator_id=${encodeURIComponent(creator.id)}`);
  els.joinModalTitle.textContent = `Join @${creator.username}`;
  els.joinModalSubtitle.textContent = "Pick a membership tier to unlock exclusive videos and fan benefits:";
  els.joinModalPlans.innerHTML = "";

  if (data.plans.length === 0) {
    els.joinModalPlans.innerHTML = `<p style="color: var(--muted); font-size: 13px;">This creator has no membership tiers configured yet.</p>`;
  } else {
    for (const plan of data.plans) {
      const isCurrent = creator.member_tier === plan.tier_code;
      const row = document.createElement("div");
      row.className = "join-plan-row";
      row.innerHTML = `
        <div class="join-plan-top">
          <div>
            <strong>${escapeHtml(plan.badge_label)} · ${escapeHtml(plan.name)}</strong>
            <div class="plan-card-price">${formatPrice(plan.price_monthly_cents)} <span>/ month</span></div>
          </div>
          <button class="${isCurrent ? "btn-secondary" : "btn-primary"}" type="button" ${isCurrent ? "disabled" : ""}>
            ${isCurrent ? "Active" : "Subscribe & Unlock"}
          </button>
        </div>
        <ul style="padding-left: 18px; font-size: 12px; color: var(--muted);">
          ${plan.perks.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}
        </ul>
      `;
      if (!isCurrent) {
        row.querySelector("button").addEventListener("click", () => subscribeToPlan(plan.id, creator.username));
      }
      els.joinModalPlans.appendChild(row);
    }
  }
  els.joinMembershipModal.classList.remove("hidden");
}

els.closeJoinModalBtn.addEventListener("click", () => {
  els.joinMembershipModal.classList.add("hidden");
});

async function togglePremium() {
  const res = await api("/api/premium/toggle", { method: "POST", body: "{}" });
  state.premiumActive = Boolean(res.active);
  showToast(state.premiumActive ? "CoClip Premium activated! Offline downloads enabled." : "CoClip Premium cancelled.");
  if (state.view === "settings") await loadMembershipsView();
  await loadFeed();
}

async function loadMembershipsView() {
  const [data, pollData, devInfo] = await Promise.all([
    api("/api/memberships"),
    api("/api/polls"),
    api("/api/device-info").catch(() => null),
  ]);
  const lanEl = document.getElementById("mobileLanUrl");
  const copyBtn = document.getElementById("copyLanUrlBtn");
  if (lanEl && devInfo) {
    lanEl.textContent = devInfo.mobile_lan_url;
    if (copyBtn) {
      copyBtn.onclick = () => {
        if (navigator.clipboard) navigator.clipboard.writeText(devInfo.mobile_lan_url).catch(() => {});
        showToast(`Copied mobile URL: ${devInfo.mobile_lan_url}`);
      };
    }
  }
  const activeMap = new Map(data.active_memberships.map((m) => [m.creator_id, m]));
  els.membershipSummaryBadge.textContent = `${data.active_memberships.length} Active`;

  const prem = data.platform_premium;
  state.premiumActive = Boolean(prem.active);
  els.premiumHeroCard.innerHTML = `
    <div class="join-plan-top">
      <div>
        <h3>⚡ ${escapeHtml(prem.name)} ${prem.active ? '<span class="member-badge-pill">Active</span>' : ""}</h3>
        <div class="plan-card-price">${formatPrice(prem.price_monthly_cents)} <span>/ month · Platform-wide pass</span></div>
      </div>
      <button id="togglePremiumBtn" class="${prem.active ? "btn-secondary" : "btn-cyan"}" type="button">
        ${prem.active ? "Cancel Premium" : "Activate CoClip Premium"}
      </button>
    </div>
    <ul>${prem.perks.map((pk) => `<li>${escapeHtml(pk)}</li>`).join("")}</ul>
  `;
  document.getElementById("togglePremiumBtn").addEventListener("click", togglePremium);

  if (data.active_memberships.length === 0) {
    els.activeMembershipsList.innerHTML = `<p style="color: var(--muted); font-size: 13px;">You haven't joined any creator memberships yet. Choose a tier below to unlock exclusive videos!</p>`;
  } else {
    els.activeMembershipsList.innerHTML = "";
    for (const act of data.active_memberships) {
      const card = document.createElement("div");
      card.className = "join-plan-row";
      card.innerHTML = `
        <div class="join-plan-top">
          <div class="plan-creator-header">
            <span class="avatar-dot" style="background: ${act.avatar_color}">${act.display_name[0]}</span>
            <div>
              <div style="font-weight: 700; font-size: 14px;">@${escapeHtml(act.username)}</div>
              <div style="font-size: 12px; color: var(--cyan);">${escapeHtml(act.badge_label)} · ${formatPrice(act.price_monthly_cents)}/mo</div>
            </div>
          </div>
          <button class="btn-secondary" type="button">Cancel</button>
        </div>
      `;
      card.querySelector("button").addEventListener("click", () => cancelMembership(act.creator_id, act.username));
      els.activeMembershipsList.appendChild(card);
    }
  }

  els.membershipPlansGrid.innerHTML = "";
  for (const plan of data.plans) {
    const active = activeMap.get(plan.creator_id);
    const isThisPlan = active && active.plan_id === plan.id;
    const card = document.createElement("div");
    card.className = "access-card";
    card.innerHTML = `
      <div class="plan-creator-header">
        <span class="avatar-dot" style="background: ${plan.avatar_color}">${plan.display_name[0]}</span>
        <div>
          <div style="font-weight: 700;">@${escapeHtml(plan.username)}</div>
          <div style="font-size: 12px; color: var(--muted);">${escapeHtml(plan.badge_label)}</div>
        </div>
      </div>
      <h3>${escapeHtml(plan.name)}</h3>
      <div class="plan-card-price">${formatPrice(plan.price_monthly_cents)} <span>/ month</span></div>
      <ul>${plan.perks.map((pk) => `<li>${escapeHtml(pk)}</li>`).join("")}</ul>
      <div class="emoji-preview-strip">
        <span style="font-size: 11px; color: var(--muted); align-self: center;">Custom Emojis:</span>
        ${(plan.custom_emojis || []).map((e) => `<span class="emoji-chip">${escapeHtml(e)}</span>`).join("")}
      </div>
      <button class="${isThisPlan ? "btn-secondary" : "btn-primary"} full-width" type="button" ${isThisPlan ? "disabled" : ""}>
        ${isThisPlan ? "✓ Current Plan" : active ? "Switch to This Tier" : "Join Membership"}
      </button>
    `;
    if (!isThisPlan) {
      card.querySelector("button.full-width").addEventListener("click", () => subscribeToPlan(plan.id, plan.username));
    }
    els.membershipPlansGrid.appendChild(card);
  }

  els.pollsList.innerHTML = "";
  for (const poll of pollData.polls) {
    const pCard = document.createElement("div");
    pCard.className = "access-card";
    pCard.innerHTML = `
      <div class="plan-creator-header">
        <span class="avatar-dot" style="background: ${poll.avatar_color}">${poll.display_name[0]}</span>
        <div>
          <div style="font-weight: 700;">@${escapeHtml(poll.username)}</div>
          <div style="font-size: 11px; color: ${poll.members_only ? "var(--pink)" : "var(--cyan)"};">
            ${poll.members_only ? "🔒 Members-Only Poll" : "🌍 Public Community Poll"} · ${poll.total_votes} vote(s)
          </div>
        </div>
      </div>
      <h3 style="color: var(--text);">${escapeHtml(poll.question)}</h3>
      <div style="display:flex; flex-direction:column; gap:6px;">
        ${poll.options
          .map((opt) => {
            const pct = poll.total_votes ? Math.round((opt.votes / poll.total_votes) * 100) : 0;
            const votedCls = poll.user_vote === opt.index ? "voted" : "";
            return `<button class="poll-option-btn ${votedCls}" data-poll-id="${poll.id}" data-opt="${opt.index}" ${poll.locked ? "disabled" : ""} type="button">
              <span>${escapeHtml(opt.label)}</span>
              <span>${poll.total_votes ? `${pct}%` : "Vote"}</span>
            </button>`;
          })
          .join("")}
      </div>
      ${poll.locked ? `<span style="font-size: 12px; color: var(--muted);">Join @${escapeHtml(poll.username)} to vote in this poll.</span>` : ""}
    `;
    pCard.querySelectorAll(".poll-option-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await api(`/api/polls/${poll.id}/vote`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ option_idx: Number(btn.dataset.opt) }),
          });
          showToast("Vote recorded!");
          await loadMembershipsView();
        } catch (err) {
          showToast(err.message);
        }
      });
    });
    els.pollsList.appendChild(pCard);
  }
}

// Navigation & Events
document.querySelectorAll(".nav-btn[data-view]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    document.querySelectorAll(".nav-btn[data-view]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");

    state.view = btn.dataset.view;
    els.feedView.classList.toggle("hidden", state.view !== "feed");
    els.accessView.classList.toggle("hidden", state.view !== "access");
    els.settingsView.classList.toggle("hidden", state.view !== "settings");

    if (state.view === "feed") {
      state.tab = btn.dataset.tab;
      state.platform = "all";
      document.querySelectorAll("#platformPills .pill-btn").forEach((p) => p.classList.remove("active"));
      if (els.linksToggleBtn) els.linksToggleBtn.classList.remove("links-filtered");
      closeLinksPopover();
      els.feedTitle.textContent = state.tab === "following" ? "Following" : "For You";
      await loadFeed();
    } else if (state.view === "settings") {
      els.commentDrawer.classList.add("hidden");
      closeLinksPopover();
      await loadMembershipsView();
    } else if (state.view === "access") {
      els.commentDrawer.classList.add("hidden");
      closeLinksPopover();
      await loadAccessGuide();
    } else {
      els.commentDrawer.classList.add("hidden");
    }
  });
});

let searchTimer;
els.searchInput.addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.search = els.searchInput.value.trim();
    if (state.view === "feed") loadFeed();
  }, 220);
});

els.closeDrawerBtn.addEventListener("click", () => {
  els.commentDrawer.classList.add("hidden");
  state.activeCommentVideoId = null;
});

els.commentForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.activeCommentVideoId) return;
  const text = els.commentInput.value.trim();
  if (!text) return;

  const res = await api(`/api/videos/${state.activeCommentVideoId}/comments`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
  });
  els.commentInput.value = "";
  await refreshComments(state.activeCommentVideoId);

  const wrap = els.videoFeed.querySelector(`[data-video-id="${state.activeCommentVideoId}"]`);
  if (wrap) {
    wrap.querySelector('[data-action="comment"] .rail-count').textContent = formatCount(res.comment_count);
  }
});

// Links Popover toggle & Platform filter pills
function closeLinksPopover() {
  if (els.linksPopover) els.linksPopover.classList.add("hidden");
  if (els.linksToggleBtn) els.linksToggleBtn.setAttribute("aria-expanded", "false");
}

if (els.linksToggleBtn && els.linksPopover) {
  els.linksToggleBtn.addEventListener("click", (e) => {
    e.stopPropagation();
    const isHidden = els.linksPopover.classList.toggle("hidden");
    els.linksToggleBtn.setAttribute("aria-expanded", String(!isHidden));
  });
}

if (els.closeLinksBtn) {
  els.closeLinksBtn.addEventListener("click", closeLinksPopover);
}

document.addEventListener("click", (e) => {
  if (!els.linksPopover || els.linksPopover.classList.contains("hidden")) return;
  if (!els.linksPopover.contains(e.target) && e.target !== els.linksToggleBtn && !els.linksToggleBtn.contains(e.target)) {
    closeLinksPopover();
  }
});

document.querySelectorAll("#platformPills .pill-btn").forEach((pill) => {
  pill.addEventListener("click", async () => {
    const clicked = pill.dataset.platform;
    const isAlreadyActive = state.platform === clicked;
    document.querySelectorAll("#platformPills .pill-btn").forEach((p) => p.classList.remove("active"));
    if (isAlreadyActive) {
      state.platform = "all";
      if (els.linksToggleBtn) els.linksToggleBtn.classList.remove("links-filtered");
    } else {
      pill.classList.add("active");
      state.platform = clicked;
      if (els.linksToggleBtn) els.linksToggleBtn.classList.add("links-filtered");
    }
    if (state.view !== "feed") {
      document.querySelector('.nav-btn[data-view="feed"][data-tab="for_you"]')?.classList.add("active");
      state.view = "feed";
      els.feedView.classList.remove("hidden");
      els.accessView.classList.add("hidden");
      els.settingsView.classList.add("hidden");
    }
    closeLinksPopover();
    await loadFeed();
  });
});

async function loadChannelsList() {
  const data = await api("/api/channels");
  state.channels = data.channels;
  if (state.channels.length === 0) {
    els.channelsList.innerHTML = `<p style="color: var(--muted); font-size: 12px;">No pages or channels connected yet.</p>`;
    return;
  }
  els.channelsList.innerHTML = "";
  for (const ch of state.channels) {
    const row = document.createElement("div");
    row.className = "channel-item";
    const modeLabel = ch.platform === "youtube" ? "Live RSS" : ch.has_token ? "Live API" : "Demo Preview";
    row.innerHTML = `
      <div class="channel-item-meta">
        <div class="channel-item-name">[${escapeHtml(ch.platform.toUpperCase())}] ${escapeHtml(ch.channel_handle)}</div>
        <div class="channel-item-sub">${escapeHtml(ch.channel_ref)} · ${modeLabel}${ch.last_error ? ` · ${escapeHtml(ch.last_error)}` : ""}</div>
      </div>
      <div style="display:flex; gap:6px; flex-shrink:0;">
        <button class="btn-secondary" type="button" data-action="sync">Sync</button>
        <button class="btn-secondary" type="button" data-action="toggle">${ch.auto_sync ? "Auto: ON" : "Auto: OFF"}</button>
        <button class="btn-secondary" type="button" data-action="remove">Remove</button>
      </div>
    `;
    row.querySelector('[data-action="sync"]').addEventListener("click", async () => {
      try {
        const res = await api("/api/channels/sync", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ channel_id: ch.id, allow_demo: true }),
        });
        showToast(`Synced ${res.imported_count} new video(s) from ${ch.channel_handle}!`);
        await loadChannelsList();
        await loadFeed();
      } catch (err) {
        showToast(err.message);
      }
    });
    row.querySelector('[data-action="toggle"]').addEventListener("click", async () => {
      await api(`/api/channels/${ch.id}/toggle`, { method: "POST", body: "{}" });
      await loadChannelsList();
    });
    row.querySelector('[data-action="remove"]').addEventListener("click", async () => {
      await api(`/api/channels/${ch.id}`, { method: "DELETE" });
      await loadChannelsList();
    });
    els.channelsList.appendChild(row);
  }
}

async function syncAllChannels(silent = false) {
  try {
    const res = await api("/api/channels/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (res.imported_count > 0) {
      showToast(`Synced ${res.imported_count} new video(s)!`);
      if (state.view === "feed") await loadFeed();
    } else if (!silent) {
      showToast("All subscribed channels are up to date.");
    }
  } catch (err) {
    if (!silent) showToast(err.message);
  }
}

els.syncNowBtn.addEventListener("click", () => syncAllChannels(false));

// Modal controls
els.openUploadBtn.addEventListener("click", () => {
  els.uploadStatus.textContent = "";
  els.embedStatus.textContent = "";
  els.channelStatus.textContent = "";
  els.webhookStatus.textContent = "";
  loadChannelsList().catch(() => {});
  els.uploadModal.classList.remove("hidden");
});

els.closeModalBtn.addEventListener("click", () => {
  els.uploadModal.classList.add("hidden");
});

document.querySelectorAll(".modal-tab").forEach((tabBtn) => {
  tabBtn.addEventListener("click", () => {
    document.querySelectorAll(".modal-tab").forEach((b) => b.classList.remove("active"));
    tabBtn.classList.add("active");
    const mode = tabBtn.dataset.modalTab;
    els.uploadForm.classList.toggle("hidden", mode !== "upload");
    els.embedForm.classList.toggle("hidden", mode !== "embed");
    els.channelsPanel.classList.toggle("hidden", mode !== "channels");
    els.webhookForm.classList.toggle("hidden", mode !== "webhook");
    if (mode === "channels") loadChannelsList().catch(() => {});
  });
});

els.embedForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    els.embedStatus.textContent = "Embedding video...";
    await api("/api/videos", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        source_url: document.getElementById("emUrl").value.trim(),
        title: document.getElementById("emTitle").value.trim(),
        description: document.getElementById("emDesc").value.trim(),
        required_tier: document.getElementById("emTier").value,
      }),
    });
    els.embedForm.reset();
    els.uploadModal.classList.add("hidden");
    showToast("Social video embedded in feed!");
    await loadFeed();
  } catch (err) {
    els.embedStatus.textContent = err.message;
  }
});

const chPlatformEl = document.getElementById("chPlatform");
const chTokenWrapEl = document.getElementById("chTokenWrap");
const chTokenEl = document.getElementById("chToken");
const chInputEl = document.getElementById("chInput");

if (chPlatformEl && chTokenWrapEl) {
  chPlatformEl.addEventListener("change", () => {
    const plat = chPlatformEl.value;
    chTokenWrapEl.classList.toggle("hidden", plat === "youtube");
    const placeholders = {
      youtube: "e.g., @GoogleDevelopers or UC_x5XG1OV2P6uZZ5FSM9Ttw",
      facebook: "e.g., Facebook Page ID or https://facebook.com/YourPage",
      instagram: "e.g., IG Business User ID or @your_instagram",
      tiktok: "e.g., @your_tiktok_handle",
    };
    if (chInputEl) chInputEl.placeholder = placeholders[plat] || "";
  });
}

els.channelAddForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const platform = chPlatformEl ? chPlatformEl.value : "youtube";
  const channelRef = chInputEl ? chInputEl.value.trim() : "";
  const accessToken = chTokenEl ? chTokenEl.value.trim() : "";
  try {
    els.channelStatus.textContent = `Connecting ${platform} page & running initial sync...`;
    const res = await api("/api/channels", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        platform,
        channel_ref: channelRef,
        access_token: accessToken,
      }),
    });
    if (chInputEl) chInputEl.value = "";
    if (chTokenEl) chTokenEl.value = "";
    els.channelStatus.textContent = `Connected ${platform} page! Synced ${res.imported_count} video(s).`;
    await loadChannelsList();
    await loadFeed();
  } catch (err) {
    els.channelStatus.textContent = err.message;
  }
});

setInterval(() => {
  if (els.autoSyncToggle && els.autoSyncToggle.checked) {
    syncAllChannels(true);
  }
}, 60000);

els.uploadForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    let videoUrl = "";
    const file = document.getElementById("upFile").files[0];
    if (file) {
      els.uploadStatus.textContent = "Uploading video file...";
      const uploadRes = await api("/api/upload", {
        method: "POST",
        headers: {
          "Content-Type": file.type || "application/octet-stream",
          "X-Filename": file.name,
        },
        body: file,
      });
      videoUrl = uploadRes.video_url;
    }

    await api("/api/videos", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: document.getElementById("upTitle").value.trim(),
        description: document.getElementById("upDesc").value.trim(),
        hashtags: document.getElementById("upTags").value.trim(),
        music_title: document.getElementById("upMusic").value.trim(),
        required_tier: document.getElementById("upTier").value,
        video_url: videoUrl,
      }),
    });

    els.uploadForm.reset();
    els.uploadModal.classList.add("hidden");
    showToast("Video published to feed!");
    await loadFeed();
  } catch (err) {
    els.uploadStatus.textContent = err.message;
  }
});

els.webhookForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    els.webhookStatus.textContent = "Sending simulated TikTok webhook...";
    await api("/api/tiktok/webhook", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        creator_id: document.getElementById("whCreator").value,
        title: document.getElementById("whTitle").value.trim(),
        description: document.getElementById("whDesc").value.trim(),
      }),
    });
    els.uploadModal.classList.add("hidden");
    showToast("TikTok webhook synced a new video!");
    if (state.view === "access") {
      await loadAccessGuide();
    } else {
      await loadFeed();
    }
  } catch (err) {
    els.webhookStatus.textContent = err.message;
  }
});

els.refreshWebhooksBtn.addEventListener("click", loadAccessGuide);

// Keyboard navigation for vertical feed
window.addEventListener("keydown", (e) => {
  if (state.view !== "feed") return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
  if (e.key === "ArrowDown") {
    e.preventDefault();
    els.videoFeed.scrollBy({ top: window.innerHeight * 0.78, behavior: "smooth" });
  } else if (e.key === "ArrowUp") {
    e.preventDefault();
    els.videoFeed.scrollBy({ top: -window.innerHeight * 0.78, behavior: "smooth" });
  }
});

loadFeed().catch((err) => showToast(err.message));

if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
}
