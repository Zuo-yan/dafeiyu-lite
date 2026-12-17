(function () {
  "use strict";

  const STATES = {
    PLAYING: "PLAYING",
    AUTH_MODAL: "AUTH_MODAL",
    CUTSCENE_JUMP: "CUTSCENE_JUMP",
    CUTSCENE_TUNNEL: "CUTSCENE_TUNNEL",
  };

  const MAX_WATER = 2;
  const JUMP_DURATION = 0.8;
  const TUNNEL_DURATION = 1.6;
  const MOVE_SPEED = 230;

  const LINES = {
    intro: "帮我往井里倒两桶水，就能打开深海工坊的暗道哦~",
    scoop: "咕咚！水桶满啦，快倒进中间的井里吧。",
    pourOne: "水位涨了一半，再来一桶！",
    pourTwo: "井口亮起来了！输入暗号就可以跳下去啦。",
    needWater: "水桶还是空的呢，先去左右两边池塘舀水吧~",
    alreadyFull: "水已经灌满啦，点古井或右上角输入暗号就能下井！",
    err400: "暗号还没填呢，先输入访问密码吧！",
    err401: "密码不对哦，这条暗道可不能随便放行！",
    err429: "尝试太多次啦，先歇五分钟再来吧。",
    errNet: "信号被深海浪潮打断了，请再试一次~",
  };

  const $ = (id) => document.getElementById(id);

  const shell = $("login-shell");
  const canvas = $("login-stage");
  const ctx = canvas ? canvas.getContext("2d") : null;
  const drop1 = $("drop-1");
  const drop2 = $("drop-2");
  const waterProgress = $("water-progress");
  const quickLoginBtn = $("quick-login-btn");
  const controlHint = $("control-hint");
  const actionBtn = $("action-btn");
  const authModal = $("auth-modal");
  const authCard = $("auth-card");
  const modalCloseBtn = $("modal-close-btn");
  const loginForm = $("login-form");
  const loginFeedback = $("login-feedback");
  const passwordInput = $("password");
  const loginSubmit = $("login-submit");
  const cutsceneSkip = $("cutscene-skip");

  if (!shell || !canvas || !ctx) return;

  const sprites = {
    front: { img: new Image(), ready: false },
    back: { img: new Image(), ready: false },
    side: { img: new Image(), ready: false },
  };

  function preloadSprites() {
    const map = {
      front: "/_login/assets/mascot_front.png",
      back: "/_login/assets/mascot_back.png",
      side: "/_login/assets/mascot_side.png",
    };
    Object.keys(map).forEach((key) => {
      const entry = sprites[key];
      entry.img.addEventListener("load", () => {
        entry.ready = true;
      });
      entry.img.addEventListener("error", () => {
        entry.ready = false;
      });
      entry.img.src = map[key];
    });
  }

  const world = {
    w: window.innerWidth,
    h: window.innerHeight,
    dpr: 1,
    time: 0,
    state: STATES.PLAYING,
    waterCount: 0,
    carrying: false,
    submitting: false,
    redirectUrl: "/",
    redirected: false,
    well: { x: 0, y: 0, r: 54 },
    ponds: [
      { x: 0, y: 0, rx: 72, ry: 48, phase: 0 },
      { x: 0, y: 0, rx: 72, ry: 48, phase: 1.9 },
    ],
    player: {
      x: 0,
      y: 0,
      targetX: null,
      targetY: null,
      pendingAction: null,
      pose: "front",
      facing: 1, // -1 左, 1 右（注：mascot_side.png 原图朝左）
      moving: false,
      walkPhase: 0,
      squish: 0,
      dizzyTimer: 0,
      dripTimer: 0,
    },
    bubble: {
      text: LINES.intro,
      timer: 5.5,
    },
    keys: new Set(),
    particles: [],
    ripples: [],
    ambientDots: [],
    tunnelRings: [],
    tunnelBubbles: [],
    cutsceneElapsed: 0,
    jumpStartX: 0,
    jumpStartY: 0,
    initializedPos: false,
  };

  function prefersReducedMotion() {
    return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function initAmbientDots() {
    world.ambientDots = [];
    for (let i = 0; i < 32; i += 1) {
      world.ambientDots.push({
        x: Math.random(),
        y: Math.random(),
        r: 1.2 + Math.random() * 2.2,
        speed: 0.008 + Math.random() * 0.016,
        phase: Math.random() * Math.PI * 2,
        gold: i % 6 === 0,
      });
    }
  }

  function initTunnelAssets() {
    world.tunnelRings = [];
    for (let i = 0; i < 12; i += 1) {
      world.tunnelRings.push({ z: i / 12 });
    }
    world.tunnelBubbles = [];
    for (let i = 0; i < 38; i += 1) {
      world.tunnelBubbles.push({
        angle: Math.random() * Math.PI * 2,
        dist: 0.15 + Math.random() * 0.85,
        z: Math.random(),
        r: 2 + Math.random() * 5,
        speed: 0.65 + Math.random() * 0.9,
      });
    }
  }

  function resizeStage() {
    const w = Math.max(320, window.innerWidth);
    const h = Math.max(420, window.innerHeight);
    const dpr = Math.min(window.devicePixelRatio || 1, 2);

    world.w = w;
    world.h = h;
    world.dpr = dpr;

    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    canvas.style.width = `${w}px`;
    canvas.style.height = `${h}px`;

    const isMobile = w < 640;
    if (isMobile) {
      world.well.x = w * 0.5;
      world.well.y = h * 0.37;
      world.well.r = Math.max(36, Math.min(46, w * 0.115));

      const pondRx = Math.max(40, Math.min(54, w * 0.138));
      const pondRy = pondRx * 0.68;
      world.ponds[0].x = w * 0.21;
      world.ponds[0].y = h * 0.56;
      world.ponds[0].rx = pondRx;
      world.ponds[0].ry = pondRy;

      world.ponds[1].x = w * 0.79;
      world.ponds[1].y = h * 0.56;
      world.ponds[1].rx = pondRx;
      world.ponds[1].ry = pondRy;
    } else {
      world.well.x = w * 0.5;
      world.well.y = h * 0.49;
      world.well.r = Math.max(48, Math.min(66, Math.min(w, h) * 0.085));

      const pondRx = Math.max(60, Math.min(92, w * 0.095));
      const pondRy = pondRx * 0.65;
      world.ponds[0].x = Math.max(pondRx + 36, w * 0.21);
      world.ponds[0].y = h * 0.51;
      world.ponds[0].rx = pondRx;
      world.ponds[0].ry = pondRy;

      world.ponds[1].x = Math.min(w - pondRx - 36, w * 0.79);
      world.ponds[1].y = h * 0.51;
      world.ponds[1].rx = pondRx;
      world.ponds[1].ry = pondRy;
    }

    if (!world.initializedPos) {
      world.player.x = world.well.x;
      world.player.y = Math.min(h - 104, world.well.y + world.well.r + (isMobile ? 210 : 138));
      world.initializedPos = true;
    } else {
      clampPlayerPosition();
    }
  }

  function clampPlayerPosition() {
    const padX = 42;
    const minY = 104;
    const maxY = Math.max(minY + 60, world.h - 76);
    world.player.x = Math.max(padX, Math.min(world.w - padX, world.player.x));
    world.player.y = Math.max(minY, Math.min(maxY, world.player.y));
  }

  function say(text, duration) {
    world.bubble.text = text;
    world.bubble.timer = duration || 3.8;
  }

  function syncDomState() {
    shell.dataset.state = world.state;
    shell.dataset.water = String(world.waterCount);
    shell.dataset.carrying = world.carrying ? "true" : "false";

    if (waterProgress) {
      waterProgress.textContent = `${world.waterCount}/${MAX_WATER}`;
    }
    if (drop1) drop1.classList.toggle("filled", world.waterCount >= 1);
    if (drop2) drop2.classList.toggle("filled", world.waterCount >= 2);

    const isCutscene = world.state === STATES.CUTSCENE_JUMP || world.state === STATES.CUTSCENE_TUNNEL;
    if (cutsceneSkip) {
      cutsceneSkip.hidden = !isCutscene;
    }
    if (authModal) {
      authModal.setAttribute("aria-hidden", String(world.state !== STATES.AUTH_MODAL));
    }

    updateActionHintAndButton();
  }

  function setState(nextState) {
    world.state = nextState;
    if (nextState !== STATES.PLAYING) {
      world.keys.clear();
      world.player.targetX = null;
      world.player.targetY = null;
      world.player.pendingAction = null;
      world.player.moving = false;
    }
    syncDomState();
    if (nextState === STATES.AUTH_MODAL && passwordInput) {
      window.setTimeout(() => {
        if (world.state === STATES.AUTH_MODAL) {
          passwordInput.focus();
        }
      }, 60);
    }
  }

  function openAuthModal() {
    if (world.state === STATES.CUTSCENE_JUMP || world.state === STATES.CUTSCENE_TUNNEL) return;
    const sub = document.querySelector(".auth-sub");
    if (sub) {
      sub.textContent = world.waterCount >= MAX_WATER
        ? "井水已满，输入访问暗号后潜入大肥鱼工作台。"
        : "快捷验证通道，输入访问暗号即可直达大肥鱼工作台。";
    }
    setState(STATES.AUTH_MODAL);
  }

  function closeAuthModal() {
    if (world.state !== STATES.AUTH_MODAL || world.submitting) return;
    setState(STATES.PLAYING);
  }

  function spawnSplash(x, y, count, colorMode) {
    for (let i = 0; i < count; i += 1) {
      const ang = -Math.PI + Math.random() * Math.PI * 2;
      const spd = 45 + Math.random() * 145;
      world.particles.push({
        x,
        y,
        vx: Math.cos(ang) * spd,
        vy: Math.sin(ang) * spd - 65,
        gravity: 340,
        r: 2.2 + Math.random() * 3.4,
        life: 0,
        maxLife: 0.48 + Math.random() * 0.38,
        glow: colorMode === "glow",
      });
    }
  }

  function spawnRipple(x, y, maxR, glow) {
    world.ripples.push({
      x,
      y,
      r: 8,
      maxR: maxR || 44,
      life: 0,
      maxLife: 0.65,
      glow: Boolean(glow),
    });
  }

  function nearestPondInfo() {
    let best = null;
    world.ponds.forEach((p, idx) => {
      const dx = (world.player.x - p.x) / (p.rx + 38);
      const dy = (world.player.y - p.y) / (p.ry + 36);
      const norm = Math.hypot(dx, dy);
      if (!best || norm < best.norm) {
        best = { pond: p, index: idx, norm };
      }
    });
    return best;
  }

  function isNearWell() {
    const d = Math.hypot(world.player.x - world.well.x, world.player.y - (world.well.y + 8));
    return d <= world.well.r + 56;
  }

  function updateActionHintAndButton() {
    if (!actionBtn || !controlHint) return;
    if (world.state !== STATES.PLAYING) {
      actionBtn.hidden = true;
      return;
    }

    const pondInfo = nearestPondInfo();
    const nearPond = pondInfo && pondInfo.norm <= 1.08;
    const nearWell = isNearWell();

    if (world.waterCount >= MAX_WATER) {
      if (nearWell) {
        actionBtn.textContent = "输入暗号下井";
        actionBtn.dataset.action = "open-modal";
        actionBtn.hidden = false;
      } else {
        actionBtn.hidden = true;
      }
      controlHint.textContent = "古井已注满！点击中央古井或按 Space 打开密码弹窗";
      return;
    }

    if (world.carrying && nearWell) {
      actionBtn.textContent = "倒入古井";
      actionBtn.dataset.action = "pour";
      actionBtn.hidden = false;
      controlHint.textContent = "按 Space / E 或点击下方按钮，将水倒入古井";
    } else if (!world.carrying && nearPond) {
      actionBtn.textContent = "舀一桶水";
      actionBtn.dataset.action = "scoop";
      actionBtn.hidden = false;
      controlHint.textContent = "按 Space / E 或点击下方按钮舀起微光池水";
    } else {
      actionBtn.hidden = true;
      if (world.w < 640) {
        controlHint.textContent = world.carrying
          ? "已提满水桶，点击中央古井倒水吧"
          : "点击左右池塘舀水，再点古井倒水";
      } else {
        controlHint.textContent = world.carrying
          ? "已提满水桶，前往中央古井倒水吧"
          : "WASD / 方向键移动，Space / E 舀水倒水，或点击池塘与古井";
      }
    }
  }

  function executeScoop(pond) {
    if (world.waterCount >= MAX_WATER) {
      say(LINES.alreadyFull, 3.2);
      return;
    }
    world.carrying = true;
    world.player.squish = 1;
    spawnSplash(pond.x, pond.y, 14, "water");
    spawnRipple(pond.x, pond.y, pond.rx * 0.9, false);
    say(LINES.scoop, 3.6);
    syncDomState();
  }

  function executePour() {
    if (world.waterCount >= MAX_WATER) {
      openAuthModal();
      return;
    }
    if (!world.carrying) {
      say(LINES.needWater, 3.2);
      return;
    }
    world.carrying = false;
    world.waterCount = Math.min(MAX_WATER, world.waterCount + 1);
    world.player.squish = 1;
    spawnSplash(world.well.x, world.well.y - 4, 20, "glow");
    spawnRipple(world.well.x, world.well.y, world.well.r * 1.45, true);

    if (world.waterCount === 1) {
      say(LINES.pourOne, 3.8);
      syncDomState();
    } else {
      say(LINES.pourTwo, 4.2);
      syncDomState();
      window.setTimeout(() => {
        if (world.state === STATES.PLAYING && world.waterCount >= MAX_WATER) {
          openAuthModal();
        }
      }, 420);
    }
  }

  function triggerContextInteraction() {
    if (world.state !== STATES.PLAYING) return;
    const nearWell = isNearWell();
    const pondInfo = nearestPondInfo();
    const nearPond = pondInfo && pondInfo.norm <= 1.08;

    if (world.waterCount >= MAX_WATER && nearWell) {
      openAuthModal();
      return;
    }
    if (world.carrying && nearWell) {
      executePour();
      return;
    }
    if (!world.carrying && nearPond) {
      executeScoop(pondInfo.pond);
      return;
    }
    if (!world.carrying && nearWell) {
      say(LINES.needWater, 3.2);
      return;
    }
    if (world.carrying && nearPond) {
      say("水桶已经满啦，快去中间的古井倒水吧~", 3.0);
    }
  }

  function pondInteractSpot(pond) {
    const towardCenter = pond.x < world.well.x ? 1 : -1;
    return {
      x: pond.x + towardCenter * (pond.rx + 18),
      y: pond.y + pond.ry * 0.35,
    };
  }

  function wellInteractSpot() {
    const dx = world.player.x - world.well.x;
    const dy = world.player.y - world.well.y;
    const len = Math.hypot(dx, dy) || 1;
    let ux = dx / len;
    let uy = dy / len;
    if (Math.abs(dy) < 12 && Math.abs(dx) < 12) {
      ux = 0;
      uy = 1;
    }
    return {
      x: world.well.x + ux * (world.well.r + 28),
      y: world.well.y + uy * (world.well.r + 28),
    };
  }

  function handleCanvasPointerDown(ev) {
    if (world.state === STATES.CUTSCENE_JUMP || world.state === STATES.CUTSCENE_TUNNEL) {
      finishRedirect();
      return;
    }
    if (world.state !== STATES.PLAYING) return;

    const rect = canvas.getBoundingClientRect();
    const px = ev.clientX - rect.left;
    const py = ev.clientY - rect.top;

    // 1. 判定点击中央古井
    const distWell = Math.hypot(px - world.well.x, py - world.well.y);
    if (distWell <= world.well.r * 1.32) {
      if (world.waterCount >= MAX_WATER) {
        if (isNearWell()) {
          openAuthModal();
        } else {
          const spot = wellInteractSpot();
          world.player.targetX = spot.x;
          world.player.targetY = spot.y;
          world.player.pendingAction = { type: "open-modal" };
        }
        return;
      }
      const spot = wellInteractSpot();
      world.player.targetX = spot.x;
      world.player.targetY = spot.y;
      world.player.pendingAction = { type: "pour" };
      spawnRipple(world.well.x, world.well.y, world.well.r * 1.15, true);
      return;
    }

    // 2. 判定点击左右池塘
    for (let i = 0; i < world.ponds.length; i += 1) {
      const p = world.ponds[i];
      const norm = Math.hypot((px - p.x) / (p.rx * 1.24), (py - p.y) / (p.ry * 1.28));
      if (norm <= 1) {
        const spot = pondInteractSpot(p);
        world.player.targetX = spot.x;
        world.player.targetY = spot.y;
        world.player.pendingAction = { type: "scoop", pondIndex: i };
        spawnRipple(p.x, p.y, p.rx * 0.8, false);
        return;
      }
    }

    // 3. 点击空地走过去
    world.player.targetX = px;
    world.player.targetY = py;
    world.player.pendingAction = null;
    spawnRipple(px, py, 24, false);
  }

  function showFormError(message) {
    if (loginFeedback) {
      loginFeedback.textContent = message;
      loginFeedback.hidden = false;
    }
    if (authCard) {
      authCard.classList.remove("shake");
      void authCard.offsetWidth;
      authCard.classList.add("shake");
    }
    world.player.dizzyTimer = 1.6;
  }

  function clearFormError() {
    if (loginFeedback) {
      loginFeedback.textContent = "";
      loginFeedback.hidden = true;
    }
  }

  function finishRedirect() {
    if (world.redirected) return;
    world.redirected = true;
    window.location.replace(world.redirectUrl || "/");
  }

  function startSuccessCutscene(redirectUrl) {
    world.redirectUrl = redirectUrl || "/";
    if (prefersReducedMotion()) {
      finishRedirect();
      return;
    }
    world.cutsceneElapsed = 0;
    world.jumpStartX = world.player.x;
    world.jumpStartY = world.player.y;
    world.carrying = false;
    world.bubble.timer = 0;
    setState(STATES.CUTSCENE_JUMP);
    spawnSplash(world.player.x, world.player.y, 10, "water");
  }

  async function handleFormSubmit(ev) {
    ev.preventDefault();
    if (world.submitting) return;

    const rawPassword = passwordInput ? passwordInput.value : "";
    if (!rawPassword) {
      showFormError("请输入访问密码。");
      say(LINES.err400, 3.6);
      if (passwordInput) passwordInput.focus();
      return;
    }

    world.submitting = true;
    clearFormError();
    if (loginSubmit) loginSubmit.disabled = true;

    try {
      const body = new URLSearchParams({ password: rawPassword }).toString();
      const resp = await fetch("/_login", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        },
        body,
      });

      let payload = null;
      try {
        payload = await resp.json();
      } catch (_err) {
        payload = null;
      }

      if (resp.ok && payload && payload.ok) {
        startSuccessCutscene(payload.redirect || "/");
        return;
      }

      const errorText =
        (payload && typeof payload.error === "string" && payload.error) ||
        (resp.status === 429
          ? "尝试次数过多，请五分钟后再试。"
          : resp.status === 400
            ? "请输入访问密码。"
            : "密码错误。");

      showFormError(errorText);
      if (resp.status === 429) {
        say(LINES.err429, 4.2);
      } else if (resp.status === 400) {
        say(LINES.err400, 3.8);
      } else {
        say(LINES.err401, 3.8);
      }
      if (passwordInput) {
        passwordInput.focus();
        passwordInput.select();
      }
    } catch (_err) {
      showFormError("网络请求异常，请重试。");
      say(LINES.errNet, 3.8);
    } finally {
      world.submitting = false;
      if (loginSubmit) loginSubmit.disabled = false;
    }
  }

  /* ==================== 状态更新 ==================== */
  function updatePlaying(dt) {
    const p = world.player;
    let vx = 0;
    let vy = 0;

    if (world.keys.has("KeyW") || world.keys.has("ArrowUp")) vy -= 1;
    if (world.keys.has("KeyS") || world.keys.has("ArrowDown")) vy += 1;
    if (world.keys.has("KeyA") || world.keys.has("ArrowLeft")) vx -= 1;
    if (world.keys.has("KeyD") || world.keys.has("ArrowRight")) vx += 1;

    if (vx !== 0 || vy !== 0) {
      p.targetX = null;
      p.targetY = null;
      p.pendingAction = null;
      const len = Math.hypot(vx, vy);
      vx /= len;
      vy /= len;
      p.x += vx * MOVE_SPEED * dt;
      p.y += vy * MOVE_SPEED * dt;
      p.moving = true;
      updatePoseFromVelocity(vx, vy);
    } else if (p.targetX !== null && p.targetY !== null) {
      const dx = p.targetX - p.x;
      const dy = p.targetY - p.y;
      const dist = Math.hypot(dx, dy);
      if (dist <= 6) {
        p.x = p.targetX;
        p.y = p.targetY;
        p.targetX = null;
        p.targetY = null;
        p.moving = false;
        p.pose = "front";
        const action = p.pendingAction;
        p.pendingAction = null;
        if (action) {
          if (action.type === "scoop") {
            executeScoop(world.ponds[action.pondIndex]);
          } else if (action.type === "pour") {
            executePour();
          } else if (action.type === "open-modal") {
            openAuthModal();
          }
        }
      } else {
        const ux = dx / dist;
        const uy = dy / dist;
        const step = Math.min(dist, MOVE_SPEED * 1.12 * dt);
        p.x += ux * step;
        p.y += uy * step;
        p.moving = true;
        updatePoseFromVelocity(ux, uy);
      }
    } else {
      p.moving = false;
      p.pose = "front";
    }

    clampPlayerPosition();

    if (p.moving) {
      p.walkPhase += dt * 11;
    } else {
      p.walkPhase = 0;
    }

    if (world.carrying) {
      p.dripTimer += dt;
      if (p.dripTimer >= 0.42) {
        p.dripTimer = 0;
        world.particles.push({
          x: p.x + p.facing * 20,
          y: p.y - 16,
          vx: (Math.random() - 0.5) * 14,
          vy: 15,
          gravity: 160,
          r: 2.1,
          life: 0,
          maxLife: 0.42,
          glow: true,
        });
      }
    }

    updateActionHintAndButton();
  }

  function updatePoseFromVelocity(vx, vy) {
    const p = world.player;
    if (Math.abs(vx) >= Math.abs(vy) * 0.72) {
      p.pose = "side";
      p.facing = vx >= 0 ? 1 : -1;
    } else if (vy < 0) {
      p.pose = "back";
    } else {
      p.pose = "front";
    }
  }

  function updateParticles(dt) {
    for (let i = world.particles.length - 1; i >= 0; i -= 1) {
      const pt = world.particles[i];
      pt.life += dt;
      if (pt.life >= pt.maxLife) {
        world.particles.splice(i, 1);
        continue;
      }
      pt.vy += pt.gravity * dt;
      pt.x += pt.vx * dt;
      pt.y += pt.vy * dt;
    }

    for (let i = world.ripples.length - 1; i >= 0; i -= 1) {
      const rp = world.ripples[i];
      rp.life += dt;
      if (rp.life >= rp.maxLife) {
        world.ripples.splice(i, 1);
        continue;
      }
      const t = rp.life / rp.maxLife;
      rp.r = 8 + (rp.maxR - 8) * (1 - Math.pow(1 - t, 2));
    }
  }

  function updateCutscene(dt) {
    world.cutsceneElapsed += dt;
    if (world.state === STATES.CUTSCENE_JUMP) {
      if (world.cutsceneElapsed >= JUMP_DURATION) {
        spawnSplash(world.well.x, world.well.y, 28, "glow");
        setState(STATES.CUTSCENE_TUNNEL);
        world.cutsceneElapsed = 0;
      }
    } else if (world.state === STATES.CUTSCENE_TUNNEL) {
      world.tunnelRings.forEach((ring) => {
        ring.z -= dt * 1.45;
        if (ring.z <= 0) ring.z += 1;
      });
      world.tunnelBubbles.forEach((b) => {
        b.z -= dt * b.speed;
        if (b.z <= 0.04) {
          b.z = 1;
          b.angle = Math.random() * Math.PI * 2;
        }
      });
      if (world.cutsceneElapsed >= TUNNEL_DURATION) {
        finishRedirect();
      }
    }
  }

  function step(dt) {
    world.time += dt;
    if (world.bubble.timer > 0) {
      world.bubble.timer = Math.max(0, world.bubble.timer - dt);
    }
    if (world.player.squish > 0) {
      world.player.squish = Math.max(0, world.player.squish - dt * 3.2);
    }
    if (world.player.dizzyTimer > 0) {
      world.player.dizzyTimer = Math.max(0, world.player.dizzyTimer - dt);
    }

    if (world.state === STATES.PLAYING) {
      updatePlaying(dt);
    } else if (world.state === STATES.CUTSCENE_JUMP || world.state === STATES.CUTSCENE_TUNNEL) {
      updateCutscene(dt);
    }

    updateParticles(dt);
  }

  /* ==================== Canvas 渲染 ==================== */
  function drawCourtyardBackground() {
    const { w, h, time, well } = world;

    const bgGrad = ctx.createRadialGradient(well.x, well.y, 24, well.x, well.y, Math.max(w, h) * 0.78);
    bgGrad.addColorStop(0, "#19434d");
    bgGrad.addColorStop(0.5, "#102735");
    bgGrad.addColorStop(1, "#08121b");
    ctx.fillStyle = bgGrad;
    ctx.fillRect(0, 0, w, h);

    // 庭院石板同心几何纹路
    ctx.save();
    ctx.translate(well.x, well.y);
    ctx.strokeStyle = world.waterCount >= MAX_WATER ? "rgba(161, 233, 216, 0.22)" : "rgba(119, 199, 213, 0.12)";
    ctx.lineWidth = 1;
    [well.r * 1.9, well.r * 3.1, well.r * 4.5].forEach((radius, idx) => {
      ctx.beginPath();
      if (idx === 1) ctx.setLineDash([4, 9]);
      else ctx.setLineDash([]);
      ctx.arc(0, 0, radius, 0, Math.PI * 2);
      ctx.stroke();
    });
    ctx.setLineDash([]);
    ctx.restore();

    // 漂浮荧光浮游光点
    world.ambientDots.forEach((dot) => {
      const yy = ((dot.y - time * dot.speed) % 1 + 1) % 1;
      const xx = dot.x + Math.sin(time * 0.8 + dot.phase) * 0.012;
      const alpha = 0.25 + 0.35 * (0.5 + 0.5 * Math.sin(time * 2.1 + dot.phase));
      ctx.fillStyle = dot.gold ? `rgba(241, 212, 155, ${alpha})` : `rgba(161, 233, 216, ${alpha})`;
      ctx.beginPath();
      ctx.arc(xx * w, yy * h, dot.r, 0, Math.PI * 2);
      ctx.fill();
    });
  }

  function drawPond(pond) {
    const { x, y, rx, ry, phase } = pond;
    const pulse = 0.5 + 0.5 * Math.sin(world.time * 2.6 + phase);
    const shouldHighlight = !world.carrying && world.waterCount < MAX_WATER && world.state === STATES.PLAYING;

    ctx.save();
    ctx.translate(x, y);

    // 交互提示光环
    if (shouldHighlight) {
      ctx.strokeStyle = `rgba(161, 233, 216, ${(0.22 + 0.26 * pulse).toFixed(2)})`;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.ellipse(0, 0, rx + 10 + pulse * 5, ry + 7 + pulse * 4, 0, 0, Math.PI * 2);
      ctx.stroke();
    }

    // 外圈鹅卵石岸边
    ctx.fillStyle = "#1c3645";
    ctx.strokeStyle = "rgba(128, 198, 206, 0.32)";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.ellipse(0, 0, rx + 6, ry + 5, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    // 池水渐变
    const waterGrad = ctx.createRadialGradient(-rx * 0.2, -ry * 0.25, 4, 0, 0, rx);
    waterGrad.addColorStop(0, "#7de3d8");
    waterGrad.addColorStop(0.55, "#2b7e8d");
    waterGrad.addColorStop(1, "#154657");
    ctx.fillStyle = waterGrad;
    ctx.beginPath();
    ctx.ellipse(0, 0, rx, ry, 0, 0, Math.PI * 2);
    ctx.fill();

    // 池面柔和水波纹
    const waveR = ((world.time * 0.45 + phase) % 1);
    ctx.strokeStyle = `rgba(220, 255, 248, ${(0.45 * (1 - waveR)).toFixed(2)})`;
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    ctx.ellipse(0, 0, rx * (0.25 + 0.65 * waveR), ry * (0.25 + 0.65 * waveR), 0, 0, Math.PI * 2);
    ctx.stroke();

    // 岸边装饰小石子
    const stones = [
      [-rx * 0.85, -ry * 0.35, 7],
      [rx * 0.82, ry * 0.42, 6],
      [-rx * 0.55, ry * 0.82, 5],
    ];
    ctx.fillStyle = "#3b5e6d";
    stones.forEach(([sx, sy, sr]) => {
      ctx.beginPath();
      ctx.arc(sx, sy, sr, 0, Math.PI * 2);
      ctx.fill();
    });

    ctx.restore();
  }

  function drawWell() {
    const { well, waterCount, time } = world;
    const { x, y, r } = well;
    const isFull = waterCount >= MAX_WATER;
    const isHalf = waterCount === 1;
    const pulse = 0.5 + 0.5 * Math.sin(time * 3.2);

    ctx.save();
    ctx.translate(x, y);

    // 满水状态：井口发光光晕
    if (isFull) {
      const aura = ctx.createRadialGradient(0, 0, r * 0.5, 0, 0, r * 2.1);
      aura.addColorStop(0, `rgba(140, 245, 224, ${(0.34 + 0.12 * pulse).toFixed(2)})`);
      aura.addColorStop(1, "rgba(140, 245, 224, 0)");
      ctx.fillStyle = aura;
      ctx.beginPath();
      ctx.arc(0, 0, r * 2.1, 0, Math.PI * 2);
      ctx.fill();
    } else if (world.carrying && world.state === STATES.PLAYING) {
      ctx.strokeStyle = `rgba(161, 233, 216, ${(0.3 + 0.35 * pulse).toFixed(2)})`;
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      ctx.arc(0, 0, r + 14 + pulse * 5, 0, Math.PI * 2);
      ctx.stroke();
    }

    // 古井阴影底座
    ctx.fillStyle = "rgba(4, 10, 16, 0.5)";
    ctx.beginPath();
    ctx.ellipse(0, 14, r + 14, (r + 14) * 0.72, 0, 0, Math.PI * 2);
    ctx.fill();

    // 石砌井圈外环
    const rimGrad = ctx.createLinearGradient(0, -r, 0, r);
    rimGrad.addColorStop(0, "#355868");
    rimGrad.addColorStop(1, "#1a303d");
    ctx.fillStyle = rimGrad;
    ctx.strokeStyle = isFull ? "#9df4e2" : "rgba(128, 198, 206, 0.42)";
    ctx.lineWidth = isFull ? 2.4 : 1.6;
    ctx.beginPath();
    ctx.ellipse(0, 0, r + 8, (r + 8) * 0.78, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    // 井圈石块刻痕与点亮符文
    for (let i = 0; i < 8; i += 1) {
      const ang = (i / 8) * Math.PI * 2 + 0.2;
      const rx = Math.cos(ang) * (r + 1);
      const ry = Math.sin(ang) * (r + 1) * 0.78;
      const lit = isFull || (isHalf && i % 2 === 0);
      ctx.fillStyle = lit ? "#a1e9d8" : "rgba(116, 168, 182, 0.3)";
      ctx.beginPath();
      ctx.arc(rx, ry, lit ? 2.8 : 2, 0, Math.PI * 2);
      ctx.fill();
    }

    // 井口内部区域
    const innerR = r * 0.8;
    const innerRy = innerR * 0.76;
    ctx.save();
    ctx.beginPath();
    ctx.ellipse(0, 0, innerR, innerRy, 0, 0, Math.PI * 2);
    ctx.clip();

    if (waterCount === 0) {
      ctx.fillStyle = "#08121a";
      ctx.fillRect(-innerR, -innerRy, innerR * 2, innerRy * 2);
      ctx.strokeStyle = "rgba(85, 118, 134, 0.25)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(-innerR * 0.4, 2);
      ctx.lineTo(0, 8);
      ctx.lineTo(innerR * 0.35, -3);
      ctx.stroke();
    } else if (isHalf) {
      ctx.fillStyle = "#0c202c";
      ctx.fillRect(-innerR, -innerRy, innerR * 2, innerRy * 2);
      const halfGrad = ctx.createRadialGradient(0, 6, 4, 0, 6, innerR);
      halfGrad.addColorStop(0, "#4eb9b8");
      halfGrad.addColorStop(1, "#144252");
      ctx.fillStyle = halfGrad;
      ctx.beginPath();
      ctx.ellipse(0, 7, innerR * 0.92, innerRy * 0.82, 0, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = "rgba(182, 250, 238, 0.42)";
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      ctx.ellipse(0, 7, innerR * (0.35 + 0.25 * pulse), innerRy * (0.3 + 0.2 * pulse), 0, 0, Math.PI * 2);
      ctx.stroke();
    } else {
      const fullGrad = ctx.createRadialGradient(0, 0, 4, 0, 0, innerR);
      fullGrad.addColorStop(0, "#d2fff4");
      fullGrad.addColorStop(0.45, "#6be0d3");
      fullGrad.addColorStop(1, "#1b6778");
      ctx.fillStyle = fullGrad;
      ctx.fillRect(-innerR, -innerRy, innerR * 2, innerRy * 2);

      ctx.strokeStyle = "rgba(255, 255, 255, 0.6)";
      ctx.lineWidth = 1.5;
      for (let k = 0; k < 2; k += 1) {
        const rr = ((time * 0.6 + k * 0.5) % 1);
        ctx.globalAlpha = 1 - rr;
        ctx.beginPath();
        ctx.ellipse(0, 0, innerR * rr, innerRy * rr, 0, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }
    ctx.restore();

    ctx.restore();
  }

  function drawRipples() {
    world.ripples.forEach((rp) => {
      const t = rp.life / rp.maxLife;
      ctx.strokeStyle = rp.glow
        ? `rgba(161, 233, 216, ${(0.7 * (1 - t)).toFixed(2)})`
        : `rgba(130, 206, 224, ${(0.55 * (1 - t)).toFixed(2)})`;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.ellipse(rp.x, rp.y, rp.r, rp.r * 0.68, 0, 0, Math.PI * 2);
      ctx.stroke();
    });
  }

  function drawBucket(x, y, full) {
    ctx.save();
    ctx.translate(x, y);

    // 提手弧线
    ctx.strokeStyle = "#d9c298";
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    ctx.arc(0, -6, 7, Math.PI, 0);
    ctx.stroke();

    // 桶身
    ctx.fillStyle = "#5f4938";
    ctx.strokeStyle = "#c9ae82";
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(-8, -5);
    ctx.lineTo(8, -5);
    ctx.lineTo(6.2, 9);
    ctx.lineTo(-6.2, 9);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

    // 桶内水面
    ctx.fillStyle = full ? "#7df4e4" : "#1a2b36";
    ctx.beginPath();
    ctx.ellipse(0, -4.5, 6.8, 2.3, 0, 0, Math.PI * 2);
    ctx.fill();

    if (full) {
      ctx.fillStyle = "rgba(161, 255, 240, 0.35)";
      ctx.beginPath();
      ctx.arc(0, -2, 11, 0, Math.PI * 2);
      ctx.fill();
    }

    ctx.restore();
  }

  function drawFallbackWhale(scale) {
    const w = 68 * scale;
    const h = 84 * scale;
    ctx.save();
    ctx.fillStyle = "#4886b6";
    ctx.strokeStyle = "#b7eef0";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.ellipse(0, -h * 0.45, w * 0.45, h * 0.38, 0, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = "#edf6f6";
    ctx.beginPath();
    ctx.arc(-w * 0.14, -h * 0.48, 4.2, 0, Math.PI * 2);
    ctx.arc(w * 0.14, -h * 0.48, 4.2, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  function drawPlayer(overrideX, overrideY, overrideScale, overrideRot, hideBucket) {
    const p = world.player;
    const x = overrideX !== undefined ? overrideX : p.x;
    const y = overrideY !== undefined ? overrideY : p.y;
    const scale = overrideScale !== undefined ? overrideScale : 1;

    const bob = p.moving ? Math.abs(Math.sin(p.walkPhase)) * 7 : Math.sin(world.time * 2.8) * 2.2;
    const walkTilt = p.moving ? Math.sin(p.walkPhase) * 0.05 : 0;
    const dizzyShake = p.dizzyTimer > 0 ? Math.sin(world.time * 28) * 4 : 0;

    let sqX = 1;
    let sqY = 1;
    if (p.squish > 0) {
      const u = 1 - p.squish;
      sqY = 1 - 0.16 * Math.exp(-5 * u) * Math.sin(u * Math.PI * 2.4);
      sqX = 1 / sqY;
    }

    // 地面柔影
    if (overrideScale === undefined) {
      ctx.fillStyle = "rgba(3, 9, 15, 0.42)";
      ctx.beginPath();
      ctx.ellipse(x, y + 4, 24 * (1 - bob * 0.015), 8.5, 0, 0, Math.PI * 2);
      ctx.fill();
    }

    ctx.save();
    ctx.translate(x + dizzyShake, y - bob);
    if (overrideRot) ctx.rotate(overrideRot);
    else ctx.rotate(walkTilt);
    ctx.scale(scale * sqX, scale * sqY);

    const entry = sprites[p.pose] || sprites.front;
    const drawHeight = 98;

    if (entry.ready) {
      const aspect = entry.img.naturalWidth / Math.max(1, entry.img.naturalHeight);
      const drawWidth = drawHeight * aspect;
      ctx.save();
      // mascot_side.png 原图朝左：向左走不翻转，向右走水平翻转
      if (p.pose === "side" && p.facing > 0) {
        ctx.scale(-1, 1);
      }
      ctx.drawImage(entry.img, -drawWidth * 0.5, -drawHeight, drawWidth, drawHeight);
      ctx.restore();
    } else {
      drawFallbackWhale(1);
    }

    // 手提水桶（仅游戏态且未满/持有或提示时绘制）
    if (!hideBucket && world.state === STATES.PLAYING && world.waterCount < MAX_WATER) {
      const sideOffset = p.pose === "side" ? p.facing * 24 : 24;
      const swing = p.moving ? Math.sin(p.walkPhase) * 2.5 : 0;
      drawBucket(sideOffset, -24 + swing, world.carrying);
    }

    // 晕眩旋转星星
    if (p.dizzyTimer > 0) {
      for (let i = 0; i < 3; i += 1) {
        const a = world.time * 6.5 + (i * Math.PI * 2) / 3;
        const sx = Math.cos(a) * 24;
        const sy = -drawHeight - 6 + Math.sin(a) * 6;
        ctx.fillStyle = "#f5d782";
        ctx.beginPath();
        ctx.arc(sx, sy, 3.2, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    ctx.restore();
  }

  function drawSpeechBubble() {
    if (world.bubble.timer <= 0 || !world.bubble.text) return;
    if (world.state === STATES.CUTSCENE_JUMP || world.state === STATES.CUTSCENE_TUNNEL) return;

    const text = world.bubble.text;
    ctx.save();
    ctx.font = '600 12.5px "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif';
    const textW = ctx.measureText(text).width;
    const padX = 13;
    const boxW = Math.min(world.w - 24, textW + padX * 2);
    const boxH = 34;

    const rawCenterX = world.player.x;
    const boxX = Math.max(12, Math.min(world.w - boxW - 12, rawCenterX - boxW * 0.5));
    const boxY = Math.max(72, world.player.y - 144);

    const alpha = world.bubble.timer < 0.4 ? world.bubble.timer / 0.4 : 1;
    ctx.globalAlpha = alpha;

    // 气泡圆角矩形
    const r = 12;
    ctx.fillStyle = "rgba(11, 27, 40, 0.9)";
    ctx.strokeStyle = "rgba(148, 232, 222, 0.55)";
    ctx.lineWidth = 1.2;
    ctx.beginPath();
    ctx.moveTo(boxX + r, boxY);
    ctx.lineTo(boxX + boxW - r, boxY);
    ctx.quadraticCurveTo(boxX + boxW, boxY, boxX + boxW, boxY + r);
    ctx.lineTo(boxX + boxW, boxY + boxH - r);
    ctx.quadraticCurveTo(boxX + boxW, boxY + boxH, boxX + boxW - r, boxY + boxH);
    ctx.lineTo(boxX + r, boxY + boxH);
    ctx.quadraticCurveTo(boxX, boxY + boxH, boxX, boxY + boxH - r);
    ctx.lineTo(boxX, boxY + r);
    ctx.quadraticCurveTo(boxX, boxY, boxX + r, boxY);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();

    // 小三角指向角色
    const tipX = Math.max(boxX + 14, Math.min(boxX + boxW - 14, rawCenterX));
    ctx.fillStyle = "rgba(11, 27, 40, 0.9)";
    ctx.beginPath();
    ctx.moveTo(tipX - 6, boxY + boxH - 1);
    ctx.lineTo(tipX, boxY + boxH + 7);
    ctx.lineTo(tipX + 6, boxY + boxH - 1);
    ctx.closePath();
    ctx.fill();

    ctx.fillStyle = "#edf9f7";
    ctx.textBaseline = "middle";
    ctx.textAlign = "center";
    ctx.fillText(text, boxX + boxW * 0.5, boxY + boxH * 0.5 + 0.5, boxW - 16);

    ctx.restore();
  }

  function drawParticles() {
    world.particles.forEach((pt) => {
      const alpha = 1 - pt.life / pt.maxLife;
      ctx.fillStyle = pt.glow
        ? `rgba(161, 248, 232, ${alpha.toFixed(2)})`
        : `rgba(122, 212, 236, ${alpha.toFixed(2)})`;
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, pt.r, 0, Math.PI * 2);
      ctx.fill();
    });
  }

  function drawCutsceneJump() {
    drawCourtyardBackground();
    world.ponds.forEach(drawPond);
    drawWell();
    drawRipples();

    const t = Math.min(1, world.cutsceneElapsed / JUMP_DURATION);
    if (t < 0.16) {
      // 蓄力蹲身
      const p = t / 0.16;
      world.player.pose = "front";
      ctx.save();
      ctx.translate(world.jumpStartX, world.jumpStartY);
      ctx.scale(1 + 0.14 * p, 1 - 0.16 * p);
      drawPlayer(0, 0, 1, 0, true);
      ctx.restore();
    } else {
      // 沿抛物线扎入古井
      const u = (t - 0.16) / 0.84;
      const easeU = 1 - Math.pow(1 - u, 1.5);
      const x = world.jumpStartX + (world.well.x - world.jumpStartX) * easeU;
      const baseY = world.jumpStartY + (world.well.y - 4 - world.jumpStartY) * easeU;
      const arc = Math.sin(u * Math.PI) * 125;
      const scale = 1 - 0.45 * u;
      const rot = u * 0.55 * (world.well.x >= world.jumpStartX ? 1 : -1);
      world.player.pose = u > 0.45 ? "back" : "front";
      drawPlayer(x, baseY - arc, scale, rot, true);
    }

    drawParticles();
  }

  function drawCutsceneTunnel() {
    const { w, h, cutsceneElapsed } = world;
    const progress = Math.min(1, cutsceneElapsed / TUNNEL_DURATION);
    const cx = w * 0.5;
    const cy = h * 0.48;
    const maxRadius = Math.hypot(w, h) * 0.65;

    // 深海暗道径向背景
    const tunnelGrad = ctx.createRadialGradient(cx, cy, 8, cx, cy, maxRadius);
    tunnelGrad.addColorStop(0, "#7deee1");
    tunnelGrad.addColorStop(0.22, "#226877");
    tunnelGrad.addColorStop(0.6, "#0d2534");
    tunnelGrad.addColorStop(1, "#040b12");
    ctx.fillStyle = tunnelGrad;
    ctx.fillRect(0, 0, w, h);

    // 高速向后飞掠的井底石壁环
    const sortedRings = [...world.tunnelRings].sort((a, b) => b.z - a.z);
    sortedRings.forEach((ring) => {
      const perspective = 1 / Math.max(0.08, ring.z * 3.8);
      const rad = Math.min(maxRadius * 1.2, 26 * perspective);
      const alpha = Math.min(0.85, (1 - ring.z) * 0.9);
      ctx.strokeStyle = `rgba(126, 224, 218, ${(alpha * 0.55).toFixed(2)})`;
      ctx.lineWidth = Math.max(1.5, 5.5 * (1 - ring.z));
      ctx.beginPath();
      ctx.ellipse(cx, cy, rad * 1.05, rad * 0.92, 0, 0, Math.PI * 2);
      ctx.stroke();
    });

    // 暗道径向水流速度线
    ctx.save();
    ctx.lineCap = "round";
    for (let i = 0; i < 16; i += 1) {
      const ang = (i / 16) * Math.PI * 2 + Math.sin(cutsceneElapsed * 2 + i) * 0.04;
      const phase = ((cutsceneElapsed * 1.8 + i * 0.17) % 1);
      const r0 = 32 + phase * maxRadius * 0.72;
      const r1 = r0 + 48 + phase * 65;
      ctx.strokeStyle = `rgba(176, 250, 240, ${(0.35 * (1 - phase)).toFixed(2)})`;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      ctx.moveTo(cx + Math.cos(ang) * r0, cy + Math.sin(ang) * r0);
      ctx.lineTo(cx + Math.cos(ang) * r1, cy + Math.sin(ang) * r1);
      ctx.stroke();
    }
    ctx.restore();

    // 高速上浮的气泡流
    world.tunnelBubbles.forEach((b) => {
      const perspective = 1 / Math.max(0.1, b.z * 3.2);
      const radial = b.dist * 60 * perspective;
      const bx = cx + Math.cos(b.angle) * radial;
      const by = cy + Math.sin(b.angle) * radial;
      const br = b.r * Math.min(2.2, 0.45 * perspective);
      ctx.fillStyle = "rgba(188, 255, 246, 0.65)";
      ctx.beginPath();
      ctx.arc(bx, by, br, 0, Math.PI * 2);
      ctx.fill();
    });

    // 尽头工坊舱门光晕逐渐放大
    const portalR = 24 + Math.pow(progress, 2.1) * maxRadius * 1.05;
    const portalGrad = ctx.createRadialGradient(cx, cy, 4, cx, cy, portalR);
    portalGrad.addColorStop(0, "rgba(225, 255, 250, 0.96)");
    portalGrad.addColorStop(0.45, "rgba(126, 236, 224, 0.55)");
    portalGrad.addColorStop(1, "rgba(22, 74, 88, 0)");
    ctx.fillStyle = portalGrad;
    ctx.beginPath();
    ctx.arc(cx, cy, portalR, 0, Math.PI * 2);
    ctx.fill();

    // 大肥鱼顺流向暗道深处潜行
    const fishScale = Math.max(0.32, 0.95 - progress * 0.55);
    const fishY = cy + 68 - progress * 46;
    const sway = Math.sin(cutsceneElapsed * 14) * 7;
    world.player.pose = "back";
    drawPlayer(cx + sway, fishY, fishScale, sway * 0.012, true);

    // 尾声青白光晕全屏淡出衔接控制台
    if (progress > 0.72) {
      const fade = (progress - 0.72) / 0.28;
      ctx.fillStyle = `rgba(218, 252, 248, ${(fade * 0.92).toFixed(2)})`;
      ctx.fillRect(0, 0, w, h);
    }
  }

  function render() {
    ctx.save();
    ctx.scale(world.dpr, world.dpr);

    if (world.state === STATES.CUTSCENE_JUMP) {
      drawCutsceneJump();
    } else if (world.state === STATES.CUTSCENE_TUNNEL) {
      drawCutsceneTunnel();
    } else {
      drawCourtyardBackground();
      world.ponds.forEach(drawPond);
      drawWell();
      drawRipples();
      drawPlayer();
      drawParticles();
      drawSpeechBubble();
    }

    ctx.restore();
  }

  /* ==================== 事件绑定与主循环 ==================== */
  function bindEvents() {
    window.addEventListener("resize", resizeStage);
    canvas.addEventListener("pointerdown", handleCanvasPointerDown);

    if (quickLoginBtn) {
      quickLoginBtn.addEventListener("click", openAuthModal);
    }
    if (modalCloseBtn) {
      modalCloseBtn.addEventListener("click", closeAuthModal);
    }
    if (authModal) {
      authModal.addEventListener("click", (ev) => {
        if (ev.target === authModal) closeAuthModal();
      });
    }
    if (actionBtn) {
      actionBtn.addEventListener("click", () => {
        const act = actionBtn.dataset.action;
        if (act === "open-modal") {
          openAuthModal();
        } else if (act === "pour") {
          executePour();
        } else if (act === "scoop") {
          const pondInfo = nearestPondInfo();
          if (pondInfo) executeScoop(pondInfo.pond);
        }
      });
    }
    if (cutsceneSkip) {
      cutsceneSkip.addEventListener("click", finishRedirect);
    }
    if (loginForm) {
      loginForm.addEventListener("submit", handleFormSubmit);
    }

    window.addEventListener("keydown", (ev) => {
      if (world.state === STATES.CUTSCENE_JUMP || world.state === STATES.CUTSCENE_TUNNEL) {
        if (ev.code === "Space" || ev.code === "Enter" || ev.code === "Escape") {
          ev.preventDefault();
          finishRedirect();
        }
        return;
      }

      if (world.state === STATES.AUTH_MODAL) {
        if (ev.code === "Escape") {
          ev.preventDefault();
          closeAuthModal();
        }
        return;
      }

      if (world.state === STATES.PLAYING) {
        if (["KeyW", "KeyA", "KeyS", "KeyD", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(ev.code)) {
          ev.preventDefault();
          world.keys.add(ev.code);
        } else if (ev.code === "Space" || ev.code === "KeyE") {
          ev.preventDefault();
          triggerContextInteraction();
        }
      }
    });

    window.addEventListener("keyup", (ev) => {
      world.keys.delete(ev.code);
    });
  }

  let lastFrame = performance.now();
  function loop(now) {
    const dt = Math.min(0.05, Math.max(0.001, (now - lastFrame) / 1000));
    lastFrame = now;
    step(dt);
    render();
    window.requestAnimationFrame(loop);
  }

  function bootstrap() {
    initAmbientDots();
    initTunnelAssets();
    preloadSprites();
    resizeStage();
    bindEvents();

    // 若服务端渲染带回了错误提示（例如非 JS 兜底提交失败），直接进入弹窗态展示
    if (loginFeedback && !loginFeedback.hidden && loginFeedback.textContent.trim()) {
      setState(STATES.AUTH_MODAL);
    } else {
      setState(STATES.PLAYING);
    }

    window.requestAnimationFrame(loop);
  }

  bootstrap();
})();
