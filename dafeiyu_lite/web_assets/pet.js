/**
 * 大肥鱼海屿手账互动桌宠引擎（参考 dsh-pet 物理与联动思路，纯原生零外链，严格兼容 Caddy CSP）
 * - 默认安稳坐在主小板凳（或左下角随行小板凳）上
 * - 支持自主下板凳漫步（原地仅留空板凳）、点击 Q 弹、拖拽拎起与轻抛反弹
 * - 支持全站操作联动：用户修改模型/人设/路由/记忆/护栏/试聊时主动跑来伴随与视觉粒子反馈，结束后走回小板凳坐下
 */
(() => {
  'use strict';

  const STORAGE_KEY = 'dafeiyu.petMode';
  const SQ_DURATION_MS = 460;
  const SQ_DEFAULT_DEPTH = 0.16;
  const WALK_SPEED_PX = 250;
  const WALK_MIN_MS = 320;
  const WALK_MAX_MS = 1240;

  const $ = (id) => document.getElementById(id);

  // 从已渲染的 img src 提取 ?v=__ASSET_VERSION__ 缓存后缀，构造三视图精灵路径
  const initSpriteSrc = $('pet-sprite')?.getAttribute('src') || '/assets/mascot_front.png';
  const vQuery = initSpriteSrc.includes('?') ? '?' + initSpriteSrc.split('?')[1] : '';
  const SPRITES = {
    front: `/assets/mascot_front.png${vQuery}`,
    side: `/assets/mascot_side.png${vQuery}`,
    back: `/assets/mascot_back.png${vQuery}`,
  };

  // 静默预加载侧身与背面立绘，防止走动换图闪烁
  [SPRITES.side, SPRITES.back].forEach((url) => {
    const img = new Image();
    img.src = url;
  });

  const IDLE_LINES = [
    '坐在小板凳上吹海风，顺便帮你看管模型配额~',
    '溜达一圈活动下鲸鱼尾巴，马上回来守着控制台！',
    '听说俄勒冈州那边服务器很凉快，群友们现在几点呀？',
    '刚才有人在群里 @ 我吗？没有的话本鱼就继续摸鱼啦~',
    '要不要试试切个模型或者给我传张新表情包呀？',
  ];

  const POKE_LINES = [
    '呜哇！戳到呆毛会变笨的啦~',
    '软乎乎的吧！要不要叫我下板凳陪你走走？',
    '本鱼正认真守着海屿手账呢，不许偷袭小鲸尾！',
    '嘿嘿，被主人摸头了好开心~',
  ];

  const petState = {
    enabled: true,
    activeTab: 'overview',
    mode: 'seated', // 'seated' | 'walking' | 'reacting' | 'dragging' | 'thrown'
    pose: 'front', // 'front' | 'side' | 'back'
    facing: 1, // 1 = 朝左（与原图朝向一致），-1 = 水平镜像朝右
    x: 0, // 宠物体脚底中心 X（px）
    y: 0, // 宠物体脚底中心 Y（px）
    vx: 0,
    vy: 0,
    walkRaf: null,
    walkToken: 0,
    throwRaf: null,
    squashRaf: null,
    squashToken: 0,
    bubbleTimer: null,
    returnTimer: null,
    idleTimer: null,
    scrollRaf: null,
    busyReaction: false,
    tapStreak: 0,
    lastTapAt: 0,
    dragInfo: null,
  };

  function prefersReducedMotion() {
    return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }

  function isMobileViewport() {
    return window.innerWidth <= 650;
  }

  function getPetDimensions() {
    if (isMobileViewport()) {
      return { w: 74, h: 98, halfW: 37 };
    }
    return { w: 94, h: 124, halfW: 47 };
  }

  function getPlayBounds() {
    const { halfW, h } = getPetDimensions();
    const minX = (window.innerWidth > 900 ? 242 : 14) + halfW;
    const maxX = Math.max(minX + 40, window.innerWidth - halfW - 18);
    const minY = Math.max(h + 26, 128);
    const maxY = Math.max(minY + 40, window.innerHeight - 20);
    return { minX, maxX, minY, maxY };
  }

  function clampPosition(x, y) {
    const b = getPlayBounds();
    return {
      x: Math.max(b.minX, Math.min(b.maxX, x)),
      y: Math.max(b.minY, Math.min(b.maxY, y)),
    };
  }

  /* ==================== 双小板凳管理（总览主板凳 + 随行左下角小板凳） ==================== */
  function isHeroStoolVisible() {
    if (petState.activeTab !== 'overview') return false;
    const heroAnchor = $('hero-stool-anchor');
    if (!heroAnchor) return false;
    const rect = heroAnchor.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && rect.bottom > 82 && rect.top < window.innerHeight - 54;
  }

  function getActiveStoolKey() {
    return isHeroStoolVisible() ? 'hero' : 'dock';
  }

  function getStoolSeatPoint(which) {
    const anchor = $(which === 'hero' ? 'hero-stool-anchor' : 'dock-stool-anchor');
    if (!anchor) return { x: window.innerWidth - 150, y: window.innerHeight - 40 };
    const rect = anchor.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) {
      return { x: window.innerWidth > 900 ? 300 : 88, y: window.innerHeight - 28 };
    }
    return {
      x: rect.left + rect.width * 0.5,
      y: rect.bottom - (which === 'hero' ? 24 : 16),
    };
  }

  function syncDutyIndicators() {
    const badge = $('duty-pet-state');
    const walkBtn = $('btn-duty-pet-walk');
    const toggleBtn = $('btn-pet-toggle');
    const toggleDot = $('pet-toggle-dot');
    const toggleLabel = $('pet-toggle-label');

    if (toggleBtn && toggleDot && toggleLabel) {
      toggleBtn.className = `badge pet-toggle-btn ${petState.enabled ? 'ok' : ''}`;
      toggleDot.className = `dot ${petState.enabled ? 'ok' : 'off'}`;
      toggleLabel.textContent = petState.enabled ? '肥鱼漫步' : '板凳休息';
      toggleBtn.setAttribute('aria-pressed', String(petState.enabled));
    }

    if (badge) {
      if (!petState.enabled) {
        badge.className = 'badge';
        badge.textContent = '已开启静坐休息模式';
      } else if (petState.mode === 'seated') {
        badge.className = 'badge ok';
        badge.textContent = '乖乖坐在小板凳上';
      } else if (petState.mode === 'walking') {
        badge.className = 'badge gemini';
        badge.textContent = '下板凳自由散步中';
      } else if (petState.mode === 'dragging' || petState.mode === 'thrown') {
        badge.className = 'badge warn';
        badge.textContent = '正在和主人互动玩耍';
      } else {
        badge.className = 'badge claude';
        badge.textContent = '已离开板凳前来陪伴操作';
      }
    }

    if (walkBtn) {
      walkBtn.textContent = petState.mode === 'seated' ? '叫她逛逛' : '叫回板凳';
    }
  }

  function syncStoolVisuals() {
    const activeKey = getActiveStoolKey();
    const heroAnchor = $('hero-stool-anchor');
    const dockWrap = $('dock-stool');
    const dockAnchor = $('dock-stool-anchor');
    const actor = $('pet-actor');
    const seated = petState.mode === 'seated';

    if (dockWrap) {
      const showDock = activeKey === 'dock' && !$('backdrop')?.classList.contains('open');
      dockWrap.classList.toggle('active', showDock);
      dockWrap.setAttribute('aria-hidden', String(!showDock));
    }

    if (heroAnchor) {
      heroAnchor.classList.toggle('is-seated', seated && activeKey === 'hero');
      heroAnchor.classList.toggle('is-away', !seated && activeKey === 'hero');
    }
    if (dockAnchor) {
      dockAnchor.classList.toggle('is-seated', seated && activeKey === 'dock');
      dockAnchor.classList.toggle('is-away', !seated && activeKey === 'dock');
    }

    if (actor) {
      actor.classList.toggle('visible', !seated);
      actor.setAttribute('aria-hidden', String(seated));
    }
    syncDutyIndicators();
  }

  function triggerStoolBounce(which) {
    const el = $(which === 'hero' ? 'hero-stool-anchor' : 'dock-stool-anchor');
    if (!el || prefersReducedMotion()) return;
    el.classList.remove('stool-bounce');
    // 强制重排以重新触发短弹动画
    void el.offsetWidth;
    el.classList.add('stool-bounce');
    setTimeout(() => el.classList.remove('stool-bounce'), 420);
  }

  /* ==================== 宠物体渲染、精灵切换与 Q 弹挤压 ==================== */
  function setSprite(pose) {
    if (petState.pose === pose) return;
    petState.pose = pose;
    const img = $('pet-sprite');
    if (img && SPRITES[pose]) {
      img.src = SPRITES[pose];
    }
  }

  function renderActorTransform() {
    const actor = $('pet-actor');
    const body = $('pet-body');
    if (!actor || !body) return;
    actor.style.left = `${Math.round(petState.x)}px`;
    actor.style.top = `${Math.round(petState.y)}px`;
    body.style.setProperty('--pet-face', String(petState.facing));
    adjustBubblePosition();
  }

  function setPoseClass(clsName) {
    const body = $('pet-body');
    if (!body) return;
    body.classList.remove(
      'is-walking',
      'pose-hop',
      'pose-peek',
      'pose-work',
      'pose-celebrate',
      'pose-startle',
      'pose-dangle'
    );
    if (clsName) body.classList.add(clsName);
  }

  function squashCurve(u, depth) {
    // 阻尼正弦回弹，复刻 dsh-pet Q 弹曲线
    if (u >= 1) return 1;
    const decay = Math.exp(-5.2 * u);
    const wave = Math.sin(u * Math.PI * 2.5);
    return 1 - depth * decay * wave;
  }

  function triggerSquash(depth = SQ_DEFAULT_DEPTH, targetEl = $('pet-body')) {
    if (!targetEl || prefersReducedMotion()) return;
    petState.squashToken += 1;
    const token = petState.squashToken;
    if (petState.squashRaf !== null) {
      cancelAnimationFrame(petState.squashRaf);
      petState.squashRaf = null;
    }
    const t0 = performance.now();
    const step = () => {
      if (petState.squashToken !== token) return;
      const u = Math.min(1, (performance.now() - t0) / SQ_DURATION_MS);
      const sy = Math.max(0.72, Math.min(1.28, squashCurve(u, depth)));
      const sx = 1 / sy;
      targetEl.style.setProperty('--pet-sq-x', sx.toFixed(4));
      targetEl.style.setProperty('--pet-sq-y', sy.toFixed(4));
      if (u < 1) {
        petState.squashRaf = requestAnimationFrame(step);
      } else {
        petState.squashRaf = null;
        targetEl.style.setProperty('--pet-sq-x', '1');
        targetEl.style.setProperty('--pet-sq-y', '1');
      }
    };
    petState.squashRaf = requestAnimationFrame(step);
  }

  /* ==================== 手账气泡与视觉微粒子特效 ==================== */
  function adjustBubblePosition() {
    const bubble = $('pet-bubble');
    if (!bubble || !bubble.classList.contains('show')) return;
    const margin = 120;
    let shiftX = 0;
    if (petState.x < margin) shiftX = Math.round(margin - petState.x);
    else if (petState.x > window.innerWidth - margin) shiftX = Math.round(window.innerWidth - margin - petState.x);
    bubble.style.setProperty('--bubble-shift-x', `${shiftX}px`);
    bubble.classList.toggle('flip-down', petState.y < 210);
  }

  function hideBubble() {
    clearTimeout(petState.bubbleTimer);
    $('pet-bubble')?.classList.remove('show');
  }

  function say(text, durationMs = 2800) {
    const bubble = $('pet-bubble');
    const textEl = $('pet-bubble-text');
    if (!bubble || !textEl || !text) return;
    clearTimeout(petState.bubbleTimer);
    textEl.textContent = text;
    bubble.classList.add('show');
    adjustBubblePosition();
    if (durationMs > 0) {
      petState.bubbleTimer = setTimeout(() => {
        bubble.classList.remove('show');
      }, durationMs);
    }
  }

  const PARTICLE_SVGS = {
    sparkle: '<svg viewBox="0 0 24 24"><path d="M12 2l2.6 7.4L22 12l-7.4 2.6L12 22l-2.6-7.4L2 12l7.4-2.6Z" fill="#f2b245"/></svg>',
    heart: '<svg viewBox="0 0 24 24"><path d="M12 21s-7-4.5-9.2-8.7C1 8.8 3.2 5 6.8 5c2.1 0 3.9 1.2 5.2 3C13.3 6.2 15.1 5 17.2 5 20.8 5 23 8.8 21.2 12.3 19 16.5 12 21 12 21Z" fill="#ec6f96"/></svg>',
    splash: '<svg viewBox="0 0 24 24"><path d="M12 3c3.5 5 6 8.4 6 11.4a6 6 0 1 1-12 0C6 11.4 8.5 8 12 3Z" fill="#59a8ea"/></svg>',
    alert: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9.5" fill="#d9822b"/><path d="M12 7v6m0 3.5v.5" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/></svg>',
    note: '<svg viewBox="0 0 24 24"><path d="M10 17.5a2.5 2.5 0 1 1-2-2.45V6l9-1.8v9.8a2.5 2.5 0 1 1-2-2.45V7.3l-5 1v9.2Z" fill="#2e6fb3"/></svg>',
  };

  function spawnParticles(kind = 'sparkle', count = 5) {
    if (prefersReducedMotion()) return;
    const layer = $('pet-fx-layer');
    if (!layer) return;
    const svgMarkup = PARTICLE_SVGS[kind] || PARTICLE_SVGS.sparkle;
    for (let i = 0; i < count; i++) {
      const node = document.createElement('span');
      node.className = 'pet-fx-item';
      const angle = (-Math.PI * 0.9) + (Math.PI * 0.8) * (count === 1 ? 0.5 : i / (count - 1)) + (Math.random() - 0.5) * 0.35;
      const dist = 28 + Math.random() * 36;
      const dx = Math.round(Math.cos(angle) * dist);
      const dy = Math.round(Math.sin(angle) * dist - 18);
      const rot = Math.round((Math.random() - 0.5) * 48);
      node.style.setProperty('--fx-dx', `${dx}px`);
      node.style.setProperty('--fx-dy', `${dy}px`);
      node.style.setProperty('--fx-rot', `${rot}deg`);
      node.innerHTML = svgMarkup;
      layer.appendChild(node);
      setTimeout(() => node.remove(), 760);
    }
  }

  /* ==================== 行走控制、离座与归座 ==================== */
  function stopMotionLoops() {
    petState.walkToken += 1;
    if (petState.walkRaf !== null) {
      cancelAnimationFrame(petState.walkRaf);
      petState.walkRaf = null;
    }
    if (petState.throwRaf !== null) {
      cancelAnimationFrame(petState.throwRaf);
      petState.throwRaf = null;
    }
    clearTimeout(petState.returnTimer);
    petState.returnTimer = null;
  }

  function leaveStoolIfNeeded() {
    if (petState.mode !== 'seated') return;
    const activeKey = getActiveStoolKey();
    const origin = getStoolSeatPoint(activeKey);
    petState.x = origin.x;
    petState.y = origin.y;
    petState.mode = 'walking';
    setSprite('front');
    syncStoolVisuals();
    triggerStoolBounce(activeKey);
    renderActorTransform();
  }

  function walkTo(targetX, targetY, { clamp = true, onArrive = null, endPose = 'front' } = {}) {
    stopMotionLoops();
    leaveStoolIfNeeded();

    const target = clamp ? clampPosition(targetX, targetY) : { x: targetX, y: targetY };
    const startX = petState.x;
    const startY = petState.y;
    const dx = target.x - startX;
    const dy = target.y - startY;
    const dist = Math.hypot(dx, dy);

    if (dist < 14 || prefersReducedMotion()) {
      petState.x = target.x;
      petState.y = target.y;
      if (Math.abs(dx) > 4) petState.facing = dx < 0 ? 1 : -1;
      setSprite(endPose);
      setPoseClass('');
      renderActorTransform();
      onArrive?.();
      return;
    }

    const duration = Math.max(WALK_MIN_MS, Math.min(WALK_MAX_MS, (dist / WALK_SPEED_PX) * 1000));
    const token = ++petState.walkToken;
    const t0 = performance.now();
    let lastStepFx = t0;

    if (Math.abs(dx) > 4) {
      petState.facing = dx < 0 ? 1 : -1;
    }
    setSprite('side');
    setPoseClass('is-walking');

    const step = (now) => {
      if (petState.walkToken !== token) return;
      const p = Math.min(1, (now - t0) / duration);
      const ease = p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2;
      petState.x = startX + dx * ease;
      petState.y = startY + dy * ease;
      renderActorTransform();

      if (now - lastStepFx > 280 && p < 0.88) {
        lastStepFx = now;
        spawnParticles('splash', 1);
      }

      if (p < 1) {
        petState.walkRaf = requestAnimationFrame(step);
      } else {
        petState.walkRaf = null;
        setPoseClass('');
        setSprite(endPose);
        triggerSquash(0.13);
        onArrive?.();
      }
    };
    petState.walkRaf = requestAnimationFrame(step);
  }

  function returnToStool({ immediate = false, silent = false } = {}) {
    stopMotionLoops();
    petState.busyReaction = false;
    const activeKey = getActiveStoolKey();
    const seat = getStoolSeatPoint(activeKey);

    if (petState.mode === 'seated') {
      syncStoolVisuals();
      return;
    }

    if (immediate || prefersReducedMotion()) {
      petState.mode = 'seated';
      setPoseClass('');
      setSprite('front');
      hideBubble();
      syncStoolVisuals();
      triggerStoolBounce(activeKey);
      return;
    }

    petState.mode = 'walking';
    syncDutyIndicators();
    if (!silent) {
      say('回小板凳坐好啦~', 1400);
    }

    walkTo(seat.x, seat.y, {
      clamp: false,
      endPose: 'front',
      onArrive: () => {
        petState.mode = 'seated';
        setPoseClass('');
        setSprite('front');
        syncStoolVisuals();
        triggerStoolBounce(activeKey);
        const sitter = $(activeKey === 'hero' ? 'hero-stool-sitter' : 'dock-stool-sitter');
        if (sitter) triggerSquash(0.15, sitter);
      },
    });
  }

  function scheduleReturnToStool(delayMs = 3000) {
    clearTimeout(petState.returnTimer);
    petState.returnTimer = setTimeout(() => {
      if (petState.mode !== 'dragging' && petState.mode !== 'thrown') {
        returnToStool();
      }
    }, delayMs);
  }

  /* ==================== 自主漫步调度 ==================== */
  function isUserEditingOrModalOpen() {
    if (document.hidden) return true;
    if ($('backdrop')?.classList.contains('open')) return true;
    const ae = document.activeElement;
    if (ae && (ae.tagName === 'TEXTAREA' || ae.tagName === 'INPUT' || ae.tagName === 'SELECT')) {
      return true;
    }
    return false;
  }

  function roamOnce({ text = '', stayMs = 3800 } = {}) {
    if (!petState.enabled && !text) return;
    const bounds = getPlayBounds();
    const { minX, maxX, minY, maxY } = bounds;
    const rx = minX + Math.random() * Math.max(20, maxX - minX);
    const ry = Math.max(minY, maxY - 190 + Math.random() * 170);

    petState.mode = 'walking';
    const line = text || IDLE_LINES[Math.floor(Math.random() * IDLE_LINES.length)];
    say(line, stayMs + 400);

    walkTo(rx, Math.min(maxY, ry), {
      clamp: true,
      endPose: Math.random() < 0.3 ? 'back' : 'front',
      onArrive: () => {
        petState.mode = 'reacting';
        setPoseClass('pose-hop');
        spawnParticles(Math.random() < 0.5 ? 'sparkle' : 'note', 4);
        syncDutyIndicators();
        scheduleReturnToStool(stayMs);
      },
    });
  }

  function scheduleNextIdleRoam() {
    clearTimeout(petState.idleTimer);
    const waitMs = 26000 + Math.random() * 20000;
    petState.idleTimer = setTimeout(() => {
      if (
        petState.enabled &&
        petState.mode === 'seated' &&
        !petState.busyReaction &&
        !prefersReducedMotion() &&
        !isUserEditingOrModalOpen()
      ) {
        roamOnce();
      }
      scheduleNextIdleRoam();
    }, waitMs);
  }

  /* ==================== 拖拽拎起与轻抛反弹 ==================== */
  function startThrowPhysics(vx, vy) {
    stopMotionLoops();
    petState.mode = 'thrown';
    petState.vx = Math.max(-1350, Math.min(1350, vx));
    petState.vy = Math.max(-1350, Math.min(1350, vy));
    setSprite('front');
    setPoseClass('pose-startle');
    syncDutyIndicators();

    let lastTs = performance.now();
    const tick = (now) => {
      if (petState.mode !== 'thrown') return;
      const dt = Math.min(0.032, Math.max(0.004, (now - lastTs) / 1000));
      lastTs = now;

      petState.vy += 980 * dt;
      petState.x += petState.vx * dt;
      petState.y += petState.vy * dt;

      const b = getPlayBounds();
      let bounced = false;
      if (petState.x < b.minX) {
        petState.x = b.minX;
        petState.vx = Math.abs(petState.vx) * 0.62;
        petState.facing = -1;
        bounced = true;
      } else if (petState.x > b.maxX) {
        petState.x = b.maxX;
        petState.vx = -Math.abs(petState.vx) * 0.62;
        petState.facing = 1;
        bounced = true;
      }
      if (petState.y < b.minY) {
        petState.y = b.minY;
        petState.vy = Math.abs(petState.vy) * 0.55;
        bounced = true;
      } else if (petState.y > b.maxY) {
        petState.y = b.maxY;
        petState.vy = -Math.abs(petState.vy) * 0.45;
        petState.vx *= 0.84;
        bounced = true;
      }

      if (bounced) {
        triggerSquash(0.2);
        spawnParticles('splash', 3);
      }

      petState.vx *= Math.pow(0.28, dt);
      petState.vy *= Math.pow(0.65, dt);
      renderActorTransform();

      if (Math.hypot(petState.vx, petState.vy) < 42 && petState.y >= b.maxY - 6) {
        petState.throwRaf = null;
        petState.mode = 'reacting';
        setPoseClass('');
        triggerSquash(0.18);
        spawnParticles('sparkle', 4);
        say('哎呦站稳了，差点滚进海里~', 2400);
        syncDutyIndicators();
        scheduleReturnToStool(3000);
        return;
      }
      petState.throwRaf = requestAnimationFrame(tick);
    };
    petState.throwRaf = requestAnimationFrame(tick);
  }

  function handleSitterTap(which) {
    if (petState.mode !== 'seated') {
      // 点击空小板凳立即把在外面漫步的大肥鱼叫回
      returnToStool();
      return;
    }
    const sitter = $(which === 'hero' ? 'hero-stool-sitter' : 'dock-stool-sitter');
    if (sitter) triggerSquash(0.18, sitter);
    const now = Date.now();
    petState.tapStreak = now - petState.lastTapAt < 1800 ? petState.tapStreak + 1 : 1;
    petState.lastTapAt = now;

    if (petState.tapStreak >= 3) {
      petState.tapStreak = 0;
      roamOnce({ text: '好吧好吧，下来陪你走两步！', stayMs: 3600 });
      return;
    }

    const line = POKE_LINES[Math.floor(Math.random() * POKE_LINES.length)];
    const origin = getStoolSeatPoint(which);
    petState.x = origin.x;
    petState.y = origin.y;
    renderActorTransform();
    say(line, 2200);
  }

  function handleActorTap() {
    triggerSquash(0.19);
    spawnParticles('heart', 5);
    setPoseClass('pose-hop');
    say(POKE_LINES[Math.floor(Math.random() * POKE_LINES.length)], 2200);
    if (!petState.busyReaction) {
      scheduleReturnToStool(3000);
    }
  }

  function setupPointerInteractions() {
    const startDragSession = (e, fromStoolWhich = null) => {
      if (e.button !== undefined && e.button !== 0) return;
      if (fromStoolWhich && petState.mode !== 'seated') {
        handleSitterTap(fromStoolWhich);
        return;
      }

      const startPt = { x: e.clientX, y: e.clientY };
      const origin = fromStoolWhich ? getStoolSeatPoint(fromStoolWhich) : { x: petState.x, y: petState.y };
      const dragSession = {
        pointerId: e.pointerId,
        fromStoolWhich,
        startX: startPt.x,
        startY: startPt.y,
        offsetX: origin.x - startPt.x,
        offsetY: origin.y - startPt.y,
        moved: false,
        samples: [{ x: startPt.x, y: startPt.y, t: performance.now() }],
      };
      petState.dragInfo = dragSession;

      const onMove = (ev) => {
        if (!petState.dragInfo || ev.pointerId !== dragSession.pointerId) return;
        const dist = Math.hypot(ev.clientX - dragSession.startX, ev.clientY - dragSession.startY);
        if (!dragSession.moved && dist >= 7) {
          dragSession.moved = true;
          stopMotionLoops();
          leaveStoolIfNeeded();
          petState.mode = 'dragging';
          petState.busyReaction = false;
          setSprite('front');
          setPoseClass('pose-dangle');
          say('哇呀！被拎起来啦~', 0);
          syncDutyIndicators();
        }
        if (dragSession.moved) {
          const next = clampPosition(ev.clientX + dragSession.offsetX, ev.clientY + dragSession.offsetY);
          petState.x = next.x;
          petState.y = next.y;
          renderActorTransform();
          const now = performance.now();
          dragSession.samples.push({ x: ev.clientX, y: ev.clientY, t: now });
          while (dragSession.samples.length > 8 && now - dragSession.samples[0].t > 120) {
            dragSession.samples.shift();
          }
        }
      };

      const onEnd = (ev) => {
        if (!petState.dragInfo || ev.pointerId !== dragSession.pointerId) return;
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onEnd);
        window.removeEventListener('pointercancel', onEnd);
        petState.dragInfo = null;

        if (!dragSession.moved) {
          if (fromStoolWhich) handleSitterTap(fromStoolWhich);
          else handleActorTap();
          return;
        }

        const samples = dragSession.samples;
        const tail = samples[samples.length - 1];
        const head = samples.find((s) => tail.t - s.t <= 110) || samples[0];
        const dt = Math.max(0.016, (tail.t - head.t) / 1000);
        const vx = (tail.x - head.x) / dt;
        const vy = (tail.y - head.y) / dt;

        if (Math.hypot(vx, vy) > 260 && !prefersReducedMotion()) {
          startThrowPhysics(vx * 0.85, vy * 0.85);
        } else {
          petState.mode = 'reacting';
          setPoseClass('');
          triggerSquash(0.16);
          say('稳稳落回地面啦~', 2000);
          syncDutyIndicators();
          scheduleReturnToStool(2800);
        }
      };

      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onEnd);
      window.addEventListener('pointercancel', onEnd);
    };

    const heroAnchor = $('hero-stool-anchor');
    const dockAnchor = $('dock-stool-anchor');
    const petBody = $('pet-body');

    heroAnchor?.addEventListener('pointerdown', (e) => startDragSession(e, 'hero'));
    dockAnchor?.addEventListener('pointerdown', (e) => startDragSession(e, 'dock'));
    petBody?.addEventListener('pointerdown', (e) => startDragSession(e, null));

    [heroAnchor, dockAnchor].forEach((anchor) => {
      anchor?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          handleSitterTap(anchor.dataset.stool);
        }
      });
    });
  }

  /* ==================== 控制台操作联动系统 ==================== */
  function findSafeSpotNear(targetEl) {
    const b = getPlayBounds();
    const drawer = $('sticker-drawer');
    if (drawer && drawer.classList.contains('open')) {
      const dr = drawer.getBoundingClientRect();
      return clampPosition(Math.max(b.minX, dr.left - 68), Math.min(b.maxY, dr.top + 260));
    }

    if (!targetEl || typeof targetEl.getBoundingClientRect !== 'function') {
      return clampPosition(window.innerWidth * 0.62, window.innerHeight - 60);
    }

    const r = targetEl.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) {
      return clampPosition(window.innerWidth * 0.62, window.innerHeight - 60);
    }

    // 优先停在目标元素右侧或左侧边缘空白处，避免挡住表单和主按钮
    const rightCandidate = r.right + 56;
    const leftCandidate = r.left - 56;
    let tx;
    if (rightCandidate <= b.maxX) tx = rightCandidate;
    else if (leftCandidate >= b.minX) tx = leftCandidate;
    else tx = Math.min(b.maxX, Math.max(b.minX, r.left + r.width * 0.85));

    const ty = Math.min(b.maxY, Math.max(b.minY, r.bottom + 24));
    return clampPosition(tx, ty);
  }

  const EVENT_SPEC = {
    model_pick: { pose: 'pose-peek', fx: 'sparkle', count: 4, text: '要换个新模型试试手感嘛？', stayMs: 5200, busy: false },
    model_switching: { pose: 'pose-work', fx: 'splash', count: 3, text: '正在切换引擎并校验双池配额…', stayMs: 12000, busy: true },
    model_switched: { pose: 'pose-celebrate', fx: 'sparkle', count: 7, text: '引擎热切换完成，新脑瓜就位啦！', stayMs: 3000, busy: false },
    routing_edit: { pose: 'pose-peek', fx: 'note', count: 3, text: '容灾链路调整中，别忘了点保存哦~', stayMs: 6000, busy: false },
    routing_saved: { pose: 'pose-celebrate', fx: 'sparkle', count: 6, text: '三级容灾链已经锁好，稳稳的！', stayMs: 2800, busy: false },
    quota_refresh: { pose: 'pose-work', fx: 'splash', count: 4, text: '潜到深海里摸一下最新额度…', stayMs: 12000, busy: true },
    quota_done: { pose: 'pose-celebrate', fx: 'sparkle', count: 6, text: '双池最新配额同步回来啦！', stayMs: 2600, busy: false },
    persona_editing: { pose: 'pose-work', fx: 'note', count: 2, text: '主人正在写人设手账，本鱼乖乖旁听~', stayMs: 8000, busy: false },
    persona_saved: { pose: 'pose-celebrate', fx: 'heart', count: 7, text: '新的人设灵魂注入成功啦~', stayMs: 3000, busy: false },
    persona_discard: { pose: 'pose-hop', fx: 'splash', count: 3, text: '还原回刚刚的稳妥人设啦~', stayMs: 2400, busy: false },
    persona_rollback: { pose: 'pose-celebrate', fx: 'sparkle', count: 5, text: '时光倒流，人设已经回滚好咯！', stayMs: 2800, busy: false },
    sticker_drawer: { pose: 'pose-peek', fx: 'heart', count: 4, text: '挑表情包中！有新图的话我超期待~', stayMs: 15000, busy: true },
    sticker_saved: { pose: 'pose-celebrate', fx: 'heart', count: 7, text: '表情包库又丰富啦，本鱼记住它了！', stayMs: 3000, busy: false },
    sticker_toggled: { pose: 'pose-hop', fx: 'sparkle', count: 4, text: '已记好这张表情包的启停状态~', stayMs: 2400, busy: false },
    sticker_deleted: { pose: 'pose-hop', fx: 'splash', count: 4, text: '这张旧图已经打包收好移出库啦~', stayMs: 2500, busy: false },
    memory_saved: { pose: 'pose-celebrate', fx: 'note', count: 6, text: '重要记忆写进手账，肯定牢牢记住！', stayMs: 2800, busy: false },
    memory_deleted: { pose: 'pose-hop', fx: 'splash', count: 4, text: '旧记忆/对话已经妥善归档清理啦~', stayMs: 2500, busy: false },
    guardrail_edit: { pose: 'pose-peek', fx: 'note', count: 3, text: '在调整护栏与时空参数嘛？记得保存哦~', stayMs: 7000, busy: false },
    guardrail_saved: { pose: 'pose-celebrate', fx: 'sparkle', count: 6, text: '新护栏与双地时空配置立即生效啦！', stayMs: 2900, busy: false },
    sandbox_thinking: { pose: 'pose-work', fx: 'note', count: 4, text: '收到消息啦，正在认真想怎么回答…', stayMs: 18000, busy: true },
    sandbox_replied: { pose: 'pose-celebrate', fx: 'heart', count: 7, text: '试聊回复送达！看看我回答得怎么样？', stayMs: 3200, busy: false },
    error: { pose: 'pose-startle', fx: 'alert', count: 4, text: '呜哇好像碰上点小插曲，快瞧瞧提示~', stayMs: 3200, busy: false },
  };

  function react(eventName, payload = {}) {
    if (!petState.enabled || petState.mode === 'dragging') return;
    if ($('confirm-modal')?.classList.contains('open')) return;

    const spec = EVENT_SPEC[eventName];
    if (!spec) return;

    const spot = findSafeSpotNear(payload.targetEl);
    const customText = payload.text || spec.text;
    petState.busyReaction = !!spec.busy;

    if (prefersReducedMotion()) {
      say(customText, Math.min(3200, spec.stayMs));
      return;
    }

    const arrive = () => {
      petState.mode = 'reacting';
      setSprite('front');
      setPoseClass(spec.pose);
      triggerSquash(spec.pose === 'pose-celebrate' ? 0.19 : 0.13);
      spawnParticles(spec.fx, spec.count);
      say(customText, spec.busy ? 10000 : spec.stayMs);
      syncDutyIndicators();
      // 即使是进行中事件也保留兜底归位时间，避免网络异常永久滞留
      scheduleReturnToStool(spec.stayMs);
    };

    const dist = Math.hypot(spot.x - petState.x, spot.y - petState.y);
    if (petState.mode !== 'seated' && dist < 44) {
      arrive();
    } else {
      say(customText, spec.busy ? 10000 : spec.stayMs);
      walkTo(spot.x, spot.y, { clamp: true, endPose: 'front', onArrive: arrive });
    }
  }

  /* ==================== 开关、切页与视口同步 ==================== */
  function setEnabled(nextEnabled, { silent = false } = {}) {
    petState.enabled = !!nextEnabled;
    try {
      localStorage.setItem(STORAGE_KEY, petState.enabled ? 'on' : 'off');
    } catch {}

    if (!petState.enabled) {
      returnToStool({ immediate: false, silent: true });
      if (!silent) say('好呀，本鱼回小板凳乖乖休息啦~', 2200);
    } else {
      syncStoolVisuals();
      if (!silent) {
        roamOnce({ text: '充电完毕，大肥鱼又活蹦乱跳上线啦！', stayMs: 3200 });
      }
    }
    syncDutyIndicators();
  }

  function onTabChange(tabName) {
    petState.activeTab = tabName || 'overview';
    if (petState.mode === 'seated') {
      syncStoolVisuals();
    } else if (petState.mode === 'reacting' && !petState.busyReaction) {
      returnToStool({ immediate: true, silent: true });
    } else {
      syncStoolVisuals();
    }
  }

  function onBackdropChange() {
    syncStoolVisuals();
  }

  function init() {
    try {
      petState.enabled = localStorage.getItem(STORAGE_KEY) !== 'off';
    } catch {
      petState.enabled = true;
    }

    $('btn-pet-toggle')?.addEventListener('click', () => {
      setEnabled(!petState.enabled);
    });

    $('btn-duty-pet-walk')?.addEventListener('click', () => {
      if (!petState.enabled) {
        setEnabled(true);
        return;
      }
      if (petState.mode === 'seated') {
        roamOnce({ text: '收到主人点名，下来溜达一圈巡逻啦~', stayMs: 3800 });
      } else {
        returnToStool();
      }
    });

    const scheduleViewportSync = () => {
      if (petState.scrollRaf !== null) return;
      petState.scrollRaf = requestAnimationFrame(() => {
        petState.scrollRaf = null;
        if (petState.mode === 'seated') {
          syncStoolVisuals();
        } else {
          const clamped = clampPosition(petState.x, petState.y);
          petState.x = clamped.x;
          petState.y = clamped.y;
          renderActorTransform();
          syncStoolVisuals();
        }
      });
    };

    window.addEventListener('scroll', scheduleViewportSync, { passive: true });
    window.addEventListener('resize', scheduleViewportSync, { passive: true });
    document.addEventListener('visibilitychange', () => {
      if (document.hidden && petState.mode !== 'seated') {
        returnToStool({ immediate: true, silent: true });
      }
    });

    setupPointerInteractions();
    syncStoolVisuals();
    scheduleNextIdleRoam();
  }

  window.DafeiyuPet = {
    init,
    react,
    onTabChange,
    onBackdropChange,
    returnToStool,
    roamOnce,
    setEnabled,
    isEnabled: () => petState.enabled,
  };
})();
