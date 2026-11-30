// Глубокая проверка: документ идёт по цепочке агентов. Продвижение привязано
// к числу реальных agent_done, а не к таймеру, поэтому анимация не обгоняет работу.
import { THREE, clamp, ease, smooth } from "../kit.js";
import { T } from "../actor.js";
import { PIPELINE_ORDER } from "../agents-config.js";

const HOLD_TILT = new THREE.Quaternion().setFromEuler(new THREE.Euler(1.05, 0, 0));
const tmpV = new THREE.Vector3();
const tmpQ = new THREE.Quaternion();

export class Doc {
  constructor(mesh, scene) {
    this.mesh = mesh;
    scene.add(mesh);
    this.mesh.visible = false;
    this.holder = null;
    this.flight = null;
    this.opacity = 0;
    this.target = 0;
  }

  show() { this.target = 1; this.mesh.visible = true; }
  hide() { this.target = 0; }

  setWorld(position, yaw = 0) {
    this.holder = null; this.flight = null;
    this.mesh.position.copy(position);
    this.mesh.quaternion.setFromEuler(new THREE.Euler(0, yaw, 0));
  }

  attach(holder) { this.holder = holder; this.flight = null; }

  fly(getTarget, duration, onDone, flat = false) {
    this.holder = null;
    this.flight = {
      from: this.mesh.position.clone(), fromQ: this.mesh.quaternion.clone(),
      getTarget, duration, onDone, flat, t: 0,
    };
  }

  update(dt, time) {
    this.opacity = smooth(this.opacity, this.target, dt, 5);
    this.mesh.userData.sheet.opacity = 1;
    this.mesh.userData.halo.opacity = this.opacity * (0.18 + Math.sin(time * 4) * 0.07);
    this.mesh.scale.setScalar(0.4 + 0.6 * this.opacity);
    if (this.opacity < 0.02 && this.target === 0) this.mesh.visible = false;
    if (this.holder) {
      this.holder.getWorldPosition(this.mesh.position);
      this.holder.getWorldQuaternion(tmpQ);
      this.mesh.quaternion.copy(tmpQ).multiply(HOLD_TILT);
    } else if (this.flight) {
      const f = this.flight;
      f.t += dt / f.duration;
      const k = ease(clamp(f.t));
      const target = f.getTarget(tmpV);
      this.mesh.position.lerpVectors(f.from, target, k);
      this.mesh.position.y += Math.sin(k * Math.PI) * 0.35;
      if (f.flat) this.mesh.quaternion.slerpQuaternions(f.fromQ, new THREE.Quaternion(), k);
      if (f.t >= 1) {
        this.flight = null;
        f.onDone?.();
      }
    }
  }
}

export class Pipeline {
  constructor(ctx, doc) {
    this.ctx = ctx;
    this.doc = doc;
    this.active = false;
    this.titles = {};
  }

  actor(key) { return this.ctx.deepActors.find((actor) => actor.key === key); }

  title(key) {
    const config = this.actor(key).config;
    return this.titles[key] || this.ctx.t(config.role);
  }

  start(keys = PIPELINE_ORDER.slice(0, 4)) {
    this.reset();
    this.active = true;
    this.done = 0;
    this.results = {};
    this.validatingSeen = false;
    this.resultSeen = false;
    this.fast = false;
    this.index = 0;
    this.chain = [...PIPELINE_ORDER.filter((key) => key !== "assembler" && keys.includes(key)), "assembler"];
    this.ctx.overlay.clearBubbles();

    for (const key of this.chain) {
      const actor = this.actor(key);
      this.ctx.idle.release(actor);
      actor.role = "pipeline";
      actor.mug.visible = false;
      actor.clear().queue(
        T.sit(this.ctx.office.desks[key].seat, "sceneStatusWaiting"),
        T.act("type", 0, () => this.holder === actor || !this.active, "sceneStatusWaiting"),
      );
    }
    this.holder = null;
    this.printFirst();
    this.updateChip();
  }

  printFirst() {
    const first = this.actor(this.chain[0]);
    const { office } = this.ctx;
    if (first.key === "payments") {
      // Принтер печатает лист, агент забирает его и садится изучать.
      const out = office.printerOut;
      this.doc.setWorld(out.clone().add(new THREE.Vector3(0, 0, -0.25)), 0);
      this.doc.show();
      office.printer.userData.light.emissive.copy(this.ctx.palette.action);
      this.doc.fly((v) => v.copy(out), 1.0, null, true);
      first.clear().queue(
        T.goto(office.spots.fax.node, "sceneStatusPrinter"),
        T.face(office.spots.fax.yaw),
        T.wait(0.3, () => !this.doc.flight),
        T.act("reach", 0.45),
        T.call(() => {
          office.printer.userData.light.emissive.copy(this.ctx.palette.low);
          this.doc.attach(first.character.hold);
          this.holder = first;
        }),
        T.sit(office.desks[first.key].seat, "sceneStatusReading"),
      );
    } else {
      const drop = office.desks[first.key].drop;
      this.doc.setWorld(drop.clone(), 0);
      this.doc.show();
      this.holder = first;
      first.clear().queue(
        T.sit(office.desks[first.key].seat, "sceneStatusReading"),
        T.call(() => this.doc.fly((v) => first.character.hold.getWorldPosition(v), 0.5, () => this.doc.attach(first.character.hold))),
      );
    }
    this.queueStudy(0);
  }

  gate(index) {
    if (this.fast || this.resultSeen || this.validatingSeen) return true;
    return this.done >= index + 1;
  }

  queueStudy(index) {
    const key = this.chain[index];
    const actor = this.actor(key);
    this.index = index;
    this.updateChip();
    const minStudy = () => (this.fast ? 0.25 : 1.8);
    if (key === "assembler") return this.queueAssembler(actor);
    const next = this.actor(this.chain[index + 1]);
    const nextDesk = this.ctx.office.desks[next.key];
    actor.queue(
      T.call(() => { actor.base.active = 1; }),
      T.act("read", 0, (_, task) => task.elapsed > minStudy() && this.gate(index), "sceneStatusReading"),
      T.call(() => {
        if (this.results[key] === false) {
          actor.queue_shrug = true;
          this.ctx.overlay.say(actor, this.ctx.t("scenePipeShrug"), 2.2, "pipeline");
        } else if (Math.random() < 0.5 || this.fast) {
          this.ctx.overlay.say(actor, this.ctx.t("scenePipePass"), 1.8, "pipeline");
        }
      }),
      T.act("shrug", 0, (_, task) => !actor.queue_shrug || task.elapsed > 0.9),
      T.call(() => { actor.queue_shrug = false; actor.base.carry = 1; }),
      T.goto(nextDesk.side, "sceneStatusCarrying"),
      T.face(nextDesk.sideYaw),
      T.call(() => {
        this.doc.fly((v) => next.character.hold.getWorldPosition(v), this.fast ? 0.3 : 0.6, () => {
          this.doc.attach(next.character.hold);
          this.holder = next;
        });
        actor.base.carry = 0;
        actor.base.active = 0;
        next.clear();
        if (!next.seat) next.queue(T.sit(this.ctx.office.desks[next.key].seat, "sceneStatusReading"));
        next.queue(T.wait(0, () => this.holder === next || !this.active));
        this.queueStudy(index + 1);
      }),
      T.wait(0.3),
      T.sit(this.ctx.office.desks[key].seat, "sceneStatusWorking"),
      T.act("type", 0, () => !this.active, "sceneStatusWorking"),
    );
  }

  queueAssembler(actor) {
    const { office } = this.ctx;
    actor.queue(
      T.call(() => { actor.base.active = 1; }),
      T.act("read", 0, (_, task) => task.elapsed > (this.fast ? 0.2 : 1.2) && (this.validatingSeen || this.resultSeen || this.fast), "sceneStatusAssembling"),
      T.call(() => this.ctx.overlay.say(actor, this.ctx.t("scenePipeAssemble"), 2.2, "pipeline")),
      T.act("type", 0, (_, task) => task.elapsed > (this.fast ? 0.2 : 0.8) && (this.resultSeen || this.fast), "sceneStatusAssembling"),
      T.call(() => { actor.base.carry = 1; }),
      T.goto(office.spots.tray.node, "sceneStatusCarrying"),
      T.face(office.spots.tray.yaw),
      T.call(() => {
        actor.base.carry = 0;
        this.doc.fly((v) => v.copy(office.trayPos), 0.5, () => {
          this.doc.setWorld(office.trayPos, 0);
          this.trayGlow = 1;
        }, true);
      }),
      T.wait(0.5),
      T.call(() => this.complete(actor)),
      T.act("cheer", 1.4, null, "sceneStatusDone"),
      T.sit(office.desks.assembler.seat, "sceneStatusDone"),
      T.wait(0, () => !this.active),
    );
  }

  setAgents(agents) {
    agents.forEach((agent) => { if (agent.title) this.titles[agent.key] = agent.title; });
    if (!this.active) return;
    const keys = agents.map((agent) => agent.key);
    const reached = this.chain.slice(0, this.index + 2);
    const rest = PIPELINE_ORDER.filter((key) => key !== "assembler" && keys.includes(key) && !reached.includes(key));
    const removed = this.chain.filter((key) => !reached.includes(key) && !rest.includes(key) && key !== "assembler");
    if (!removed.length) return this.updateChip();
    this.chain = [...reached.filter((key) => key !== "assembler"), ...rest, "assembler"];
    removed.forEach((key) => this.releaseActor(this.actor(key)));
    this.updateChip();
  }

  agentDone(key, ok) {
    if (!this.active) return;
    this.done += 1;
    this.results[key] = ok;
  }

  validating() { this.validatingSeen = true; }

  result() { this.resultSeen = true; }

  // Обработка закончилась раньше анимации — сжимаем оставшиеся шаги.
  finish() {
    if (!this.active) return;
    this.resultSeen = true;
    this.fast = true;
    this.chain.forEach((key) => { this.actor(key).timeScale = 2.6; });
  }

  complete(actor) {
    this.ctx.overlay.say(actor, this.ctx.t("scenePipeDone"), 3.2, "done");
    this.ctx.setState("completed");
    this.ctx.overlay.setChip(this.ctx.t("sceneChipDone"));
    this.chain.forEach((key) => { this.actor(key).timeScale = 1; });
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.end(), 3800);
  }

  releaseActor(actor) {
    actor.base.active = 0;
    actor.base.carry = 0;
    actor.timeScale = 1;
    actor.clear();
    actor.role = "idle";
  }

  end() {
    this.active = false;
    this.trayGlow = 0;
    this.doc.hide();
    (this.chain || []).forEach((key) => this.releaseActor(this.actor(key)));
    this.ctx.overlay.setChip("");
    if (this.ctx.state === "completed" || this.ctx.state === "error") this.ctx.setState("idle");
  }

  error() {
    if (!this.active) return;
    const speaker = this.holder || this.actor(this.chain[0]);
    this.ctx.overlay.say(speaker, this.ctx.t("scenePipeError"), 2.8, "pipeline");
    this.ctx.overlay.setChip("");
    clearTimeout(this.timer);
    this.end();
  }

  reset() {
    clearTimeout(this.timer);
    if (this.active) {
      this.active = false;
      (this.chain || []).forEach((key) => this.releaseActor(this.actor(key)));
    }
    this.trayGlow = 0;
  }

  updateChip() {
    if (!this.active) return;
    const key = this.chain[this.index];
    this.ctx.overlay.setChip(this.ctx.t("sceneChipStep", { n: this.index + 1, total: this.chain.length, name: this.title(key) }));
  }

  update(dt) {
    const glow = this.ctx.office.trayGlow.material;
    glow.opacity = smooth(glow.opacity, (this.trayGlow || 0) * 0.55, dt, 4);
  }
}
