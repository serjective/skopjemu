import RefinementGoals
import Yugo.Exec

namespace PowerPC
open Yugo YugoExport

theorem add_with_carry_refines : AddWithCarryRefines := by
  intro left right carry
  have hl := left.isLt
  have hr := right.isLt
  -- Widened sums cannot wrap, so the 64-bit modulus can be eliminated.
  have wide0 : ((left.toNat : Int) + right.toNat) % 18446744073709551616 =
      (left.toNat : Int) + right.toNat := Int.emod_eq_of_lt (by omega) (by omega)
  have wide1 : ((left.toNat : Int) + right.toNat + 1) % 18446744073709551616 =
      (left.toNat : Int) + right.toNat + 1 := Int.emod_eq_of_lt (by omega) (by omega)
  cases carry <;>
    simp (disch := yugo_side) only [ppc_semantics.add_word, yugo_exec]
  all_goals
    by_cases h0 : 4294967296 ≤ left.toNat + right.toNat
    all_goals by_cases h1 : 4294967296 ≤ left.toNat + right.toNat + 1
    all_goals simp (disch := omega) [Yugo.lt, Yugo.value, Yugo.sub, Yugo.checked, Yugo.fits, Yugo.convert,
      BitVec.toNat_setWidth, BitVec.toNat_add, BitVec.toNat_sub,
      BitVec.toNat_ofNat, BitVec.toNat_ofInt, wide0, wide1, h0, h1,
      Yugo.ok_bind, Yugo.pure_eq_ok, Yugo.map_ok]
    all_goals
      repeat' (split <;> simp_all [Yugo.ok_bind, Yugo.pure_eq_ok, Yugo.map_ok,
        BitVec.toNat_setWidth, BitVec.toNat_add, BitVec.toNat_sub,
        BitVec.toNat_ofNat, BitVec.toNat_ofInt])
      all_goals omega
end PowerPC
