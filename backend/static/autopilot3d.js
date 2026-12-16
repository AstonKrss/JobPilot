/* Autopilot 3D 场景：岗位星系
 *
 * 中心是一颗玻璃质感的"简历核心"（透射材质 + 环境光反射），
 * 每个找到的岗位是一个光点，按匹配度决定离核心的远近（越合适越近），按状态决定颜色：
 *   排队中 = 主色紫  · 已打招呼 = 绿 · HR 回复 = 琥珀（会脉动）· 失败 = 灰
 * 可以拖动旋转；鼠标悬停光点显示岗位名。
 *
 * 为什么是 ES module + CDN：three.js 只有这一页用，不进全站打包；CDN 不可用时退回静态图（CSS 里的 fallback）。
 * 数据来源：autopilot.js 渲染完看板后派发 `apx:data` 事件。
 */
let THREE;
try {
  THREE = await import('https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js');
} catch {
  try { THREE = await import('https://unpkg.com/three@0.160.0/build/three.module.js'); } catch { THREE = null; }
}

const stage = document.getElementById('apx-stage');
const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;

if (!THREE || !stage) {
  if (stage) stage.insertAdjacentHTML('afterbegin', '<div class="apx-stage-fallback"></div>');
} else {
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  stage.prepend(renderer.domElement);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(38, 1, 0.1, 100);
  camera.position.set(0, 0.5, 5.4);

  // 环境：用一个渐变房间生成反射贴图，玻璃才有"iOS 质感"的高光
  const pmrem = new THREE.PMREMGenerator(renderer);
  const envScene = new THREE.Scene();
  const envGeo = new THREE.SphereGeometry(10, 32, 16);
  const envMat = new THREE.ShaderMaterial({
    side: THREE.BackSide,
    uniforms: {},
    vertexShader: 'varying vec3 vP; void main(){ vP = position; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }',
    fragmentShader: `varying vec3 vP; void main(){ float h = normalize(vP).y * .5 + .5;
      vec3 top = vec3(.86,.84,1.0); vec3 mid = vec3(.98,.98,1.0); vec3 bot = vec3(.72,.78,.98);
      vec3 c = mix(bot, mid, smoothstep(.0,.55,h)); c = mix(c, top, smoothstep(.55,1.,h));
      float spot = smoothstep(.92,1.,dot(normalize(vP), normalize(vec3(.6,.7,.4)))); c += spot*1.6;
      gl_FragColor = vec4(c,1.); }`,
  });
  envScene.add(new THREE.Mesh(envGeo, envMat));
  scene.environment = pmrem.fromScene(envScene, 0.02).texture;

  scene.add(new THREE.AmbientLight(0xffffff, 0.6));
  const key = new THREE.DirectionalLight(0xffffff, 1.4); key.position.set(3, 4, 5); scene.add(key);
  const rim = new THREE.PointLight(0x8b7cf6, 18, 12); rim.position.set(-3, -1, 2); scene.add(rim);

  const world = new THREE.Group();
  scene.add(world);

  // 核心：玻璃球 + 内部发光核
  const core = new THREE.Mesh(
    new THREE.IcosahedronGeometry(1.05, 6),
    new THREE.MeshPhysicalMaterial({
      color: 0xffffff, metalness: 0, roughness: 0.06, transmission: 1, thickness: 1.2, ior: 1.45,
      clearcoat: 1, clearcoatRoughness: 0.05, iridescence: 0.6, iridescenceIOR: 1.3, envMapIntensity: 1.4,
      attenuationColor: new THREE.Color(0xb9b2ff), attenuationDistance: 2.5,
    }),
  );
  world.add(core);
  const inner = new THREE.Mesh(
    new THREE.IcosahedronGeometry(0.42, 3),
    new THREE.MeshStandardMaterial({ color: 0x5b5bd6, emissive: 0x6d5ff0, emissiveIntensity: 1.6, roughness: 0.3, metalness: 0.2 }),
  );
  world.add(inner);

  // 轨道环（玻璃细环）
  const rings = [];
  [1.9, 2.6, 3.3].forEach((r, i) => {
    const ring = new THREE.Mesh(
      new THREE.TorusGeometry(r, 0.008, 8, 160),
      new THREE.MeshBasicMaterial({ color: 0x8b7cf6, transparent: true, opacity: 0.22 - i * 0.04 }),
    );
    ring.rotation.x = Math.PI / 2 + (i - 1) * 0.28;
    ring.rotation.y = i * 0.5;
    world.add(ring); rings.push(ring);
  });

  // 背景粒子
  const dustGeo = new THREE.BufferGeometry();
  const N = 420; const pos = new Float32Array(N * 3);
  for (let i = 0; i < N; i += 1) {
    const r = 3.6 + Math.random() * 3; const t = Math.random() * Math.PI * 2; const p = Math.acos(2 * Math.random() - 1);
    pos[i * 3] = r * Math.sin(p) * Math.cos(t); pos[i * 3 + 1] = r * Math.cos(p) * 0.6; pos[i * 3 + 2] = r * Math.sin(p) * Math.sin(t);
  }
  dustGeo.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  const dust = new THREE.Points(dustGeo, new THREE.PointsMaterial({ color: 0x7c74e8, size: 0.025, transparent: true, opacity: 0.55, depthWrite: false }));
  world.add(dust);

  // 岗位节点
  const COLORS = { pending: 0x5b5bd6, claimed: 0x5b5bd6, sent: 0x22c55e, replied: 0xf59e0b, failed: 0xa1a1b5, skipped: 0x94a3b8 };
  const nodeGroup = new THREE.Group(); world.add(nodeGroup);
  const nodeGeo = new THREE.SphereGeometry(1, 24, 16);
  let nodes = [];

  function setJobs(greets) {
    nodes.forEach((n) => { nodeGroup.remove(n.mesh); nodeGroup.remove(n.line); n.mesh.material.dispose(); n.line.geometry.dispose(); });
    nodes = [];
    (greets || []).slice(0, 60).forEach((g, i) => {
      const status = g.hr_replies > 0 ? 'replied' : g.status;
      const fit = Math.max(0, Math.min(100, g.fit || 0));
      const radius = 3.4 - (fit / 100) * 1.7;              // 越合适越靠近核心
      const theta = i * 2.399963 + (g.job_id % 7) * 0.13;  // 黄金角均匀铺开
      const tilt = Math.sin(i * 1.7) * 0.55;
      const color = COLORS[status] || 0x5b5bd6;
      const mat = new THREE.MeshPhysicalMaterial({ color, emissive: color, emissiveIntensity: status === 'replied' ? 1.4 : 0.7, roughness: 0.2, clearcoat: 1, metalness: 0.1 });
      const mesh = new THREE.Mesh(nodeGeo, mat);
      const size = 0.07 + (fit / 100) * 0.07 + (status === 'replied' ? 0.04 : 0);
      mesh.scale.setScalar(size);
      mesh.userData = { g, radius, theta, tilt, speed: 0.06 + (1 - fit / 100) * 0.05, base: size, status };
      nodeGroup.add(mesh);
      const lineGeo = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), new THREE.Vector3()]);
      const line = new THREE.Line(lineGeo, new THREE.LineBasicMaterial({ color, transparent: true, opacity: status === 'sent' || status === 'replied' ? 0.35 : 0.12 }));
      nodeGroup.add(line);
      nodes.push({ mesh, line });
    });
  }

  // 交互：拖动旋转 + 悬停提示
  const tip = document.createElement('div');
  tip.className = 'apx-stage-chip';
  tip.style.cssText = 'display:none;animation:none;pointer-events:none;transform:translate(-50%,-140%)';
  stage.appendChild(tip);
  let dragging = false; let lx = 0; let ly = 0; let rotY = 0; let rotX = 0.15; let vel = 0.0015;
  const ray = new THREE.Raycaster(); const mouse = new THREE.Vector2(-9, -9);
  stage.addEventListener('pointerdown', (e) => { dragging = true; lx = e.clientX; ly = e.clientY; stage.setPointerCapture(e.pointerId); stage.style.cursor = 'grabbing'; });
  stage.addEventListener('pointerup', () => { dragging = false; stage.style.cursor = 'grab'; });
  stage.addEventListener('pointerleave', () => { mouse.set(-9, -9); tip.style.display = 'none'; });
  stage.addEventListener('pointermove', (e) => {
    const r = stage.getBoundingClientRect();
    mouse.x = ((e.clientX - r.left) / r.width) * 2 - 1; mouse.y = -((e.clientY - r.top) / r.height) * 2 + 1;
    if (dragging) { vel = (e.clientX - lx) * 0.0006; rotY += (e.clientX - lx) * 0.006; rotX = Math.max(-0.6, Math.min(0.8, rotX + (e.clientY - ly) * 0.004)); lx = e.clientX; ly = e.clientY; }
    tip.style.left = `${e.clientX - r.left}px`; tip.style.top = `${e.clientY - r.top}px`;
  });
  stage.style.cursor = 'grab';

  function resize() {
    const w = stage.clientWidth; const h = stage.clientHeight;
    if (!w || !h) return;
    renderer.setSize(w, h, false); camera.aspect = w / h; camera.updateProjectionMatrix();
  }
  new ResizeObserver(resize).observe(stage); resize();

  const clock = new THREE.Clock();
  let visible = true;
  new IntersectionObserver(([en]) => { visible = en.isIntersecting; }).observe(stage);

  function tick() {
    requestAnimationFrame(tick);
    if (!visible || document.hidden || !document.getElementById('view-autopilot').classList.contains('active')) return;
    const t = clock.getElapsedTime();
    if (!dragging && !reduce) { rotY += vel; vel += (0.0015 - vel) * 0.02; }
    world.rotation.y = rotY; world.rotation.x = rotX;
    core.rotation.y = t * 0.12; core.rotation.z = Math.sin(t * 0.3) * 0.1;
    inner.scale.setScalar(1 + Math.sin(t * 2) * 0.06);
    rings.forEach((r, i) => { r.rotation.z = t * (0.05 + i * 0.03); });
    dust.rotation.y = -t * 0.01;
    nodes.forEach(({ mesh, line }) => {
      const d = mesh.userData; const a = d.theta + (reduce ? 0 : t * d.speed);
      mesh.position.set(Math.cos(a) * d.radius, Math.sin(a * 0.7 + d.tilt) * d.radius * 0.28 + d.tilt * 0.6, Math.sin(a) * d.radius);
      if (d.status === 'replied') mesh.scale.setScalar(d.base * (1 + Math.sin(t * 4) * 0.25));
      const p = line.geometry.attributes.position; p.setXYZ(1, mesh.position.x, mesh.position.y, mesh.position.z); p.needsUpdate = true;
    });
    // 悬停
    ray.setFromCamera(mouse, camera);
    const hit = ray.intersectObjects(nodes.map((n) => n.mesh))[0];
    if (hit) {
      const g = hit.object.userData.g;
      tip.innerHTML = `<b>${Math.round(g.fit || 0)}</b> · ${String(g.title || '').replace(/[<>&]/g, '')}`;
      tip.style.display = 'block';
      stage.style.cursor = 'pointer';
    } else if (tip.style.display !== 'none') { tip.style.display = 'none'; stage.style.cursor = dragging ? 'grabbing' : 'grab'; }
    renderer.render(scene, camera);
  }
  tick();

  stage.addEventListener('click', () => {
    ray.setFromCamera(mouse, camera);
    const hit = ray.intersectObjects(nodes.map((n) => n.mesh))[0];
    if (hit) window.dispatchEvent(new CustomEvent('apx:focus', { detail: hit.object.userData.g.id }));
  });

  window.addEventListener('apx:data', (e) => setJobs(e.detail && e.detail.greets));
  if (window.__apxLast) setJobs(window.__apxLast.greets);
}
