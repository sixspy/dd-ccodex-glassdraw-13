(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  const COOL_SEAT = "C2";

  // 申请单状态 → 灯位语义。关键口径：只有正式胜出（won/promoted）才亮成功绿；
  // shadow 是落选进影子候冷匣，只能亮候冷灯，绝不画成双成功假绿；
  // conflict 是甲车道事务冲突提交失败，亮红。
  function requestLamp(status) {
    if (status === "won" || status === "promoted") {
      return { lamp: "success", cls: "cool-lamp-green", label: "成功·正式占用" };
    }
    if (status === "shadow") {
      return { lamp: "wait", cls: "cool-lamp-wait", label: "影子候冷·未占座" };
    }
    if (status === "conflict") {
      return { lamp: "danger", cls: "cool-lamp-danger", label: "冲突·提交失败" };
    }
    return { lamp: "pending", cls: "cool-lamp-gray", label: status || "待定" };
  }

  function eventLabel(type) {
    const map = {
      cooling_acquired: "事务胜出·正式占位",
      cooling_conflict: "甲车道冲突·提交失败",
      cooling_shadowed: "乙车道落选·入影子候冷匣",
      cooling_promoted: "确认后原子升正",
      cooling_released: "冷却位释放",
    };
    return map[type] || type;
  }

  const AnnealView = defineComponent({
    name: "AnnealView",
    setup() {
      const curves = ref([]);
      const runId = ref(1);
      const segForm = ref({
        segment_no: 1,
        hold_minutes: 30,
        setpoint_celsius: 500,
        cool_rate_c_per_min: 0.6,
        fan_feedback_ok: 1,
      });
      const msg = ref("");
      const err = ref("");

      // glassdraw-13 冷却位 C2 单一事实源（服务端状态口）
      const cool = ref(null);
      const coolMsg = ref("");
      const coolErr = ref("");
      const raceBusy = ref(false);

      async function refresh() {
        try {
          const res = await GlassApi.anneal.runCurves(runId.value);
          curves.value = res.items || [];
        } catch (e) {
          err.value = e.message;
        }
      }

      // 点灯只认服务端状态口；任何写操作返回后都重新拉取，
      // 绝不用两个请求各自的 200 响应在本地各亮一盏绿。
      async function refreshCooling() {
        const res = await GlassApi.anneal.coolingState(COOL_SEAT);
        cool.value = res;
      }

      async function saveSeg() {
        err.value = "";
        try {
          await GlassApi.anneal.saveSegment(runId.value, segForm.value);
          msg.value = "已保存第 " + segForm.value.segment_no + " 段";
          await refresh();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function activate(segNo) {
        err.value = "";
        try {
          await GlassApi.anneal.activate(runId.value, segNo);
          msg.value = "已切换段控至 " + segNo;
          await refresh();
        } catch (e) {
          err.value = e.message;
        }
      }

      // 工控屏双闪复现：两张申请单在浏览器侧也齐射；最终灯位以 refreshCooling 为准
      async function fireRace(lane) {
        coolErr.value = "";
        coolMsg.value = "";
        raceBusy.value = true;
        const stamp = Date.now();
        const orders = [
          "GD-F13-UI-" + stamp + "-A",
          "GD-F13-UI-" + stamp + "-B",
        ];
        const call = lane === "yi"
          ? GlassApi.anneal.coolingShadowClaim
          : GlassApi.anneal.coolingClaim;
        try {
          const settled = await Promise.allSettled(
            orders.map(function (no) {
              return call({ request_no: no, seat_code: COOL_SEAT, run_id: Number(runId.value) });
            })
          );
          await refreshCooling();
          const okCount = settled.filter(function (s) { return s.status === "fulfilled"; }).length;
          const rejected = settled.filter(function (s) { return s.status === "rejected"; });
          if (lane === "jia") {
            coolMsg.value =
              "甲事务齐射完成：" + okCount + " 路提交成功、" + rejected.length +
              " 路冲突失败；C2 以数据库事务胜出者为准，正式占用仅一条。";
          } else {
            coolMsg.value =
              "乙车道齐射完成：胜出一路正式占 C2，落选一路进入影子候冷匣（" +
              (cool.value && cool.value.cooling_shadow_waiting != null ? cool.value.cooling_shadow_waiting : 1) +
              " 条等候）。";
          }
        } catch (e) {
          coolErr.value = e.message;
          try { await refreshCooling(); } catch (_e) { /* 保留错误 */ }
        } finally {
          raceBusy.value = false;
        }
      }

      async function promoteShadow(queueId) {
        coolErr.value = "";
        coolMsg.value = "";
        try {
          const r = await GlassApi.anneal.coolingPromote(queueId);
          coolMsg.value = "影子申请 " + (r.request && r.request.request_no) + " 已原子升正 C2";
          await refreshCooling();
        } catch (e) {
          coolErr.value = e.message;
          await refreshCooling();
        }
      }

      async function releaseC2() {
        coolErr.value = "";
        coolMsg.value = "";
        try {
          await GlassApi.anneal.coolingRelease(COOL_SEAT, {});
          coolMsg.value = "C2 已释放，影子候冷记录可确认升正";
          await refreshCooling();
        } catch (e) {
          coolErr.value = e.message;
        }
      }

      onMounted(function () {
        refresh();
        refreshCooling().catch(function (e) { coolErr.value = e.message; });
      });

      function statusBadge(s) {
        if (s === "broken") return h("span", { class: "badge err" }, "断点");
        if (s === "running") return h("span", { class: "badge warn" }, "运行中");
        if (s === "logged") return h("span", { class: "badge ok" }, "已入窑志");
        return h("span", { class: "badge" }, s);
      }

      function renderCoolingPanel() {
        const state = cool.value;
        const c2 = state && state.c2 ? state.c2 : null;
        const occupied = !!(c2 && c2.status === "occupied");
        const seatLamp = h(
          "span",
          {
            class: "cool-lamp " + (occupied ? "cool-lamp-green" : "cool-lamp-gray"),
            "data-testid": "c2-seat-lamp",
            "data-lamp": occupied ? "success" : "free",
          },
          occupied
            ? "● C2 已占 · 事务胜出单 " + (c2.occupant_request_no || "—")
            : "● C2 空闲"
        );

        const seatInfo = c2
          ? h("div", { class: "cool-seat-meta" }, [
              h("span", {}, "所属机次：" + (c2.run_code || c2.occupant_run_id || "—") +
                (c2.furnace_lane ? "（" + c2.furnace_lane + "）" : "")),
              h("span", {}, "持有人：" + (c2.lock_owner || "—")),
              h("span", {}, "令牌：" + (c2.lock_token || "—")),
            ])
          : h("div", { class: "cool-seat-meta" }, "冷却位状态加载中…");

        const seatRows = (state && state.seats ? state.seats : []).map(function (s) {
          const lamp = s.status === "occupied"
            ? h("span", { class: "cool-lamp cool-lamp-green" }, "已占")
            : h("span", { class: "cool-lamp cool-lamp-gray" }, "空闲");
          return h("tr", { key: s.seat_code }, [
            h("td", {}, s.seat_code),
            h("td", {}, s.zone || s.seat_label),
            h("td", {}, lamp),
            h("td", {}, s.occupant_request_no || "—"),
            h("td", {}, s.run_code || "—"),
            h("td", {}, s.lock_token || "—"),
          ]);
        });

        const requestRows = (state && state.requests ? state.requests : []).map(function (r) {
          const lamp = requestLamp(r.status);
          return h("tr", { key: r.id, "data-cool-request": r.request_no, "data-status": r.status }, [
            h("td", {}, r.request_no),
            h("td", {}, r.seat_code),
            h("td", {}, r.run_code || r.run_id || "—"),
            h("td", {}, r.applicant || "—"),
            h("td", {}, r.lane_mode === "yi" ? "乙·影子候冷" : "甲·事务抢位"),
            h("td", {}, h("span", {
              class: "cool-lamp " + lamp.cls,
              "data-request-lamp": lamp.lamp,
            }, lamp.label)),
          ]);
        });

        const shadowRows = (state && state.shadow_queue ? state.shadow_queue : []).map(function (q) {
          return h("tr", { key: q.id, "data-shadow-request": q.request_no }, [
            h("td", {}, q.request_no),
            h("td", {}, q.position),
            h("td", {}, q.run_code || q.run_id || "—"),
            h("td", {}, q.applicant || "—"),
            h("td", {}, h("span", { class: "cool-lamp cool-lamp-wait" }, "候冷中")),
            h("td", {}, h("button", {
              class: "secondary",
              disabled: q.status !== "waiting",
              onClick: function () { promoteShadow(q.id); },
            }, "确认升正")),
          ]);
        });

        const traceRows = (state && state.events ? state.events.slice(-8) : []).map(function (e) {
          return h("tr", { key: e.id }, [
            h("td", {}, e.created_at),
            h("td", {}, eventLabel(e.event_type)),
            h("td", {}, e.winner || "—"),
            h("td", {}, e.loser || "—"),
          ]);
        });

        return h("div", { class: "card cool-card", "data-seat": COOL_SEAT }, [
          h("div", { class: "cool-head" }, [
            h("h3", {}, "段间冷却位 · C2 双申请抢位（glassdraw-13）"),
            h("div", { class: "cool-counts" }, [
              h("span", { class: "cool-count-pill" }, "正式占用 " + (state ? state.cooling_occupied_count : "—")),
              h("span", { class: "cool-count-pill wait" }, "影子候冷 " + (state ? state.cooling_shadow_waiting : "—")),
            ]),
          ]),
          coolErr.value ? h("div", { class: "alert error" }, coolErr.value) : null,
          coolMsg.value ? h("div", { class: "alert ok" }, coolMsg.value) : null,
          h("div", { class: "toolbar cool-toolbar" }, [
            h("button", { disabled: raceBusy.value, onClick: function () { fireRace("jia"); } },
              raceBusy.value ? "齐射中…" : "工控屏双闪复现 · 甲事务抢 C2"),
            h("button", { class: "secondary", disabled: raceBusy.value, onClick: function () { fireRace("yi"); } },
              "乙车道 · 落选入影子匣"),
            h("button", { class: "secondary", onClick: releaseC2 }, "释放 C2"),
            h("button", { class: "secondary", onClick: refreshCooling }, "刷新冷位事实"),
          ]),
          // C2 座位级唯一灯位：页面是否“双成功假绿”就看这张卡与台账灯
          h("div", { class: "cool-seat-card", "data-seat-card": COOL_SEAT }, [
            h("div", { class: "cool-seat-line" }, [seatLamp]),
            seatInfo,
          ]),
          h("h4", {}, "冷却座位台账（与窑位占用牌 K-* 分表，不得混用）"),
          h("div", { class: "table-wrap" }, [
            h("table", { class: "data" }, [
              h("thead", {}, h("tr", {}, [
                h("th", {}, "座位"), h("th", {}, "区段"), h("th", {}, "状态"),
                h("th", {}, "胜出申请单"), h("th", {}, "所属机次"), h("th", {}, "互斥令牌"),
              ])),
              h("tbody", {}, seatRows),
            ]),
          ]),
          h("h4", {}, "冷却申请单（灯位由服务端裁决状态驱动）"),
          h("div", { class: "table-wrap" }, [
            h("table", { class: "data" }, [
              h("thead", {}, h("tr", {}, [
                h("th", {}, "申请单号"), h("th", {}, "座位"), h("th", {}, "所属机次"),
                h("th", {}, "申请人"), h("th", {}, "车道"), h("th", {}, "裁决灯"),
              ])),
              h("tbody", {}, requestRows),
            ]),
          ]),
          h("h4", {}, "影子候冷匣（乙写法落选单；确认腾空后原子升正）"),
          h("div", { class: "table-wrap" }, [
            h("table", { class: "data" }, [
              h("thead", {}, h("tr", {}, [
                h("th", {}, "申请单号"), h("th", {}, "候冷位次"), h("th", {}, "所属机次"),
                h("th", {}, "申请人"), h("th", {}, "状态"), h("th", {}, "操作"),
              ])),
              h("tbody", {}, shadowRows),
            ]),
          ]),
          h("h4", {}, "编年审计 · cooling:C2 抢位痕"),
          h("div", { class: "table-wrap" }, [
            h("table", { class: "data" }, [
              h("thead", {}, h("tr", {}, [
                h("th", {}, "时间"), h("th", {}, "事件"), h("th", {}, "胜出"), h("th", {}, "落选"),
              ])),
              h("tbody", {}, traceRows),
            ]),
          ]),
        ]);
      }

      return function render() {
        return h("div", {}, [
          h("h2", { class: "page-title" }, "退火曲线"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          msg.value ? h("div", { class: "alert ok" }, msg.value) : null,
          renderCoolingPanel(),
          h("div", { class: "grid-2" }, [
            h("div", { class: "card" }, [
              h("h3", {}, "段参数录入"),
              h("label", {}, "机次 ID"),
              h("input", {
                type: "number",
                value: runId.value,
                onInput: function (e) {
                  runId.value = Number(e.target.value);
                },
              }),
              h("button", { class: "secondary", onClick: refresh }, "载入曲线"),
              h("label", {}, "段号"),
              h("input", {
                type: "number",
                value: segForm.value.segment_no,
                onInput: function (e) {
                  segForm.value.segment_no = Number(e.target.value);
                },
              }),
              h("label", {}, "保温分钟"),
              h("input", {
                type: "number",
                value: segForm.value.hold_minutes,
                onInput: function (e) {
                  segForm.value.hold_minutes = Number(e.target.value);
                },
              }),
              h("label", {}, "设定温度 ℃"),
              h("input", {
                type: "number",
                value: segForm.value.setpoint_celsius,
                onInput: function (e) {
                  segForm.value.setpoint_celsius = Number(e.target.value);
                },
              }),
              h("label", {}, "降温速率 ℃/min"),
              h("input", {
                type: "number",
                step: "0.1",
                value: segForm.value.cool_rate_c_per_min,
                onInput: function (e) {
                  segForm.value.cool_rate_c_per_min = Number(e.target.value);
                },
              }),
              h("label", {}, "风机反馈正常"),
              h(
                "select",
                {
                  value: String(segForm.value.fan_feedback_ok),
                  onChange: function (e) {
                    segForm.value.fan_feedback_ok = Number(e.target.value);
                  },
                },
                [h("option", { value: "1" }, "正常"), h("option", { value: "0" }, "中断")]
              ),
              h("button", { onClick: saveSeg }, "保存段"),
            ]),
            h("div", { class: "card" }, [
              h("h3", {}, "曲线分段表"),
              h(
                "table",
                { class: "data" },
                h("thead", {}, [
                  h("tr", {}, [
                    h("th", {}, "段"),
                    h("th", {}, "保温"),
                    h("th", {}, "设定温"),
                    h("th", {}, "状态"),
                    h("th", {}, "操作"),
                  ]),
                ]),
                h(
                  "tbody",
                  {},
                  curves.value.map(function (c) {
                    return h("tr", { key: c.id }, [
                      h("td", {}, c.segment_no),
                      h("td", {}, c.hold_minutes + " min"),
                      h("td", {}, c.setpoint_celsius + " ℃"),
                      h("td", {}, statusBadge(c.segment_status)),
                      h(
                        "td",
                        {},
                        h(
                          "button",
                          { class: "secondary", onClick: function () { activate(c.segment_no); } },
                          "开下一段"
                        )
                      ),
                    ]);
                  })
                )
              ),
            ]),
          ]),
        ]);
      };
    },
  });

  global.GlassAnnealView = AnnealView;
})(window);
