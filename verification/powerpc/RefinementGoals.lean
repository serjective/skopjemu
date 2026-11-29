import YugoExport

namespace PowerPC
def AddWithCarryRefines : Prop :=
  ∀ (left right : BitVec 32) (carry : Bool),
    (YugoExport.ppc_semantics.add_word left right carry).map
      (fun result => (result.value.toNat, result.carry)) =
    .ok (let sum := left.toNat + right.toNat + (if carry then 1 else 0)
         (sum % 4294967296, decide (4294967296 ≤ sum)))
end PowerPC
