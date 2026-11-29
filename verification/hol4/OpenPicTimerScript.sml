open HolKernel Parse boolLib bossLib arithmeticTheory wordsTheory integerTheory;
open YugoExecTheory YugoExecLibTheory YugoTypesTheory YugoExportTheory TimerCountTheory;
val _ = new_theory "OpenPicTimer";

Definition timer_running_def:
  timer_running t = (y_powermac_2eOpenPicTimer_field_base t && 0x80000000w = 0w)
End
Definition timer_reload_def:
  timer_reload t = w2n (y_powermac_2eOpenPicTimer_field_base t && 0x7FFFFFFFw)
End

val fields = [y_powermac_2eOpenPicTimer_field_base_def, y_powermac_2eOpenPicTimer_field_current_def,
  y_powermac_2eOpenPicTimer_field_toggled_def, y_powermac_2eOpenPicTimer_f0_def,
  y_powermac_2eOpenPicTimer_f1_def, y_powermac_2eOpenPicTimer_f2_def];

Theorem word32_as_num:
  !w:word32. ?n. w = n2w n /\ n < 4294967296
Proof
  gen_tac \\ qspec_then `w` strip_assume_tac ranged_word_nchotomy
  \\ qexists_tac `n` \\ fs [dimword_32]
QED
Theorem word64_as_num:
  !w:word64. ?n. w = n2w n /\ n < 18446744073709551616
Proof
  gen_tac \\ qspec_then `w` strip_assume_tac ranged_word_nchotomy
  \\ qexists_tac `n` \\ fs [dimword_64]
QED

Theorem ygx_sub_num:
  !c (a:'a word) b. w2n b <= w2n a ==> ygx_sub F c a b = YgxOk (n2w (w2n a - w2n b))
Proof
  rpt strip_tac
  \\ `a - b = n2w (w2n a - w2n b)` by simp [n2w_sub, n2w_w2n]
  \\ metis_tac [ygx_sub_unsigned_ok]
QED

Theorem divrem_num:
  !remainder a b. 0 < b /\ a < 18446744073709551616 /\ b < 18446744073709551616 ==>
    ygx_divrem remainder F (n2w a : word64) (n2w b) = YgxOk (n2w (if remainder then a MOD b else a DIV b))
Proof
  rpt strip_tac
  \\ `w2n (n2w a : word64) = a /\ w2n (n2w b : word64) = b` by simp [dimword_64]
  \\ `w2n (n2w b : word64) <> 0` by (ASM_REWRITE_TAC [] \\ decide_tac)
  \\ metis_tac [ygx_divrem_unsigned_ok]
QED

Theorem advance_exec_model:
  !t ticks res t'.
    timer_running t /\ 0 < timer_reload t /\ 0 < w2n (y_powermac_2eOpenPicTimer_field_current t) ==>
    y_powermac_2eOpenPicTimer_2eadvance_exec_runs t ticks (res,t') ==>
    y_powermac_2eOpenPicTimer_field_base t' = y_powermac_2eOpenPicTimer_field_base t /\
    (res, w2n (y_powermac_2eOpenPicTimer_field_current t'), y_powermac_2eOpenPicTimer_field_toggled t') =
      count_advance (timer_reload t)
        (w2n (y_powermac_2eOpenPicTimer_field_current t), y_powermac_2eOpenPicTimer_field_toggled t)
        (w2n ticks)
Proof
  rpt gen_tac \\ Cases_on `t`
  \\ rename [`y_powermac_2eOpenPicTimer_mk base cur tog`]
  \\ `?tk. ticks = n2w tk /\ tk < 18446744073709551616` by metis_tac [word64_as_num]
  \\ `?c. cur = n2w c /\ c < 4294967296` by metis_tac [word32_as_num]
  \\ `?r. base && 0x7FFFFFFFw = n2w r /\ r < 4294967296` by metis_tac [word32_as_num]
  \\ gvs ([timer_running_def, timer_reload_def, dimword_32] @ fields)
  \\ strip_tac
  \\ simp ([y_powermac_2eOpenPicTimer_2eadvance_exec_runs_eq,
            y_powermac_2eOpenPicTimer_2erunning_exec_runs_eq,
            y_powermac_2eOpenPicTimer_2ereload_5fcount_exec_runs_eq,
            ygx_value_unsigned, ygx_bool_not_def, ygx_cast_unsigned_ok] @ fields)
  \\ Cases_on `tk = 0`
  >- (simp [count_advance_def, dimword_32, dimword_64] \\ strip_tac \\ gvs [dimword_32, dimword_64])
  \\ Cases_on `tk < c`
  >- (simp [ygx_cast_unsigned_ok, ygx_sub_num, count_advance_def, dimword_32, dimword_64]
      \\ strip_tac \\ gvs [dimword_32, dimword_64])
  \\ `(tk - c) DIV r <= tk - c /\ (tk - c) MOD r < r` by metis_tac [DIV_LESS_EQ, MOD_LESS]
  \\ `((tk - c) DIV r) MOD 2 < 2` by simp []
  \\ `((tk - c) DIV r) MOD 2 MOD 18446744073709551616 = ((tk - c) DIV r) MOD 2` by simp [LESS_MOD]
  \\ simp [divrem_num, ygx_sub_num, ygx_cast_unsigned_ok, dimword_32, dimword_64, count_advance_def, EVEN_MOD2]
  \\ rw [] \\ gvs [dimword_32, dimword_64, EVEN_MOD2]
QED
Theorem count_advance_positive:
  !r c g t. 0 < r /\ 0 < c ==> 0 < FST (SND (count_advance r (c,g) t))
Proof
  rpt strip_tac
  \\ `(t - c) MOD r < r` by simp [MOD_LESS]
  \\ rw [count_advance_def]
QED

(* Splitting an elapsed interval does not change the timer: advancing by a and
   then by b reaches the state of advancing once by a + b, and an expiry is
   reported exactly when either part reported one. *)
Theorem advance_exec_additive:
  !t a b r1 t1 r2 t2 r3 t3.
    timer_running t /\ 0 < timer_reload t /\ 0 < w2n (y_powermac_2eOpenPicTimer_field_current t) /\
    w2n a + w2n b < 18446744073709551616 /\
    y_powermac_2eOpenPicTimer_2eadvance_exec_runs t a (r1,t1) /\
    y_powermac_2eOpenPicTimer_2eadvance_exec_runs t1 b (r2,t2) /\
    y_powermac_2eOpenPicTimer_2eadvance_exec_runs t (a + b) (r3,t3) ==>
    t3 = t2 /\ (r3 <=> r1 \/ r2)
Proof
  rpt gen_tac \\ strip_tac
  \\ qspecl_then [`t`, `a`, `r1`, `t1`] mp_tac advance_exec_model
  \\ ASM_REWRITE_TAC [] \\ strip_tac
  \\ `timer_running t1 /\ timer_reload t1 = timer_reload t` by fs [timer_running_def, timer_reload_def]
  \\ `0 < w2n (y_powermac_2eOpenPicTimer_field_current t1)` by
       metis_tac [count_advance_positive, pairTheory.FST, pairTheory.SND]
  \\ qspecl_then [`t1`, `b`, `r2`, `t2`] mp_tac advance_exec_model
  \\ ASM_REWRITE_TAC [] \\ strip_tac
  \\ qspecl_then [`t`, `a + b`, `r3`, `t3`] mp_tac advance_exec_model
  \\ ASM_REWRITE_TAC [] \\ strip_tac
  \\ `w2n (a + b) = w2n a + w2n b` by simp [word_add_def, dimword_64]
  \\ qspecl_then [`timer_reload t`, `w2n (y_powermac_2eOpenPicTimer_field_current t)`,
                   `y_powermac_2eOpenPicTimer_field_toggled t`, `w2n a`, `w2n b`] mp_tac count_advance_additive
  \\ ASM_REWRITE_TAC []
  \\ rpt (qpat_x_assum `_ = count_advance _ _ _` (assume_tac o GSYM))
  \\ Cases_on `t2` \\ Cases_on `t3`
  \\ gvs fields
QED

val _ = export_theory();
