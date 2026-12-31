// Small LLVM 18 adapter. Keep IR syntax, mangling, metadata, and loop analysis in LLVM.
#include "llvm/Analysis/AssumptionCache.h"
#include "llvm/Analysis/LoopInfo.h"
#include "llvm/Analysis/ScalarEvolution.h"
#include "llvm/Analysis/ScalarEvolutionExpressions.h"
#include "llvm/Analysis/TargetLibraryInfo.h"
#include "llvm/Demangle/Demangle.h"
#include "llvm/IR/Dominators.h"
#include "llvm/IR/IntrinsicInst.h"
#include "llvm/IR/Module.h"
#include "llvm/IR/Verifier.h"
#include "llvm/IRReader/IRReader.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/SourceMgr.h"
#include "llvm/TargetParser/Triple.h"
#include <map>

using namespace llvm;
using namespace llvm::json;

static Function *findTop(Module &M, StringRef top) {
  Function *match = nullptr;
  for (auto &F : M) {
    if (F.isDeclaration())
      continue;
    std::string name = demangle(F.getName().str());
    if (F.getName() == top || StringRef(name).split('(').first == top) {
      if (match)
        return nullptr;
      match = &F;
    }
  }
  return match;
}

static bool hardware(Instruction &I) { return !isa<DbgInfoIntrinsic>(I); }

struct Extractor {
  Function &F;
  LLVMContext &C;
  const DataLayout &layout;
  DominatorTree dom;
  LoopInfo loops;
  std::map<const llvm::Value *, std::string> ids;
  Object memories;
  unsigned memCount = 0;

  Extractor(Function &F)
      : F(F), C(F.getContext()), layout(F.getParent()->getDataLayout()), dom(F), loops(dom) {
    unsigned bb = 0, op = 0;
    for (auto &A : F.args()) {
      ids[&A] = "arg_" + std::to_string(A.getArgNo());
      if (A.getType()->isPointerTy())
        memories[ids[&A]] = A.getName();
    }
    for (auto &B : F) {
      ids[&B] = "bb_" + std::to_string(bb++);
      for (auto &I : B)
        if (hardware(I)) {
          ids[&I] = "op_" + std::to_string(op++);
          if (isa<AllocaInst>(I))
            memories[ids[&I]] = I.getName();
        }
    }
  }

  std::string token(llvm::Value *V) {
    if (ids.count(V))
      return ids.at(V);
    if (isa<GlobalValue>(V)) {
      std::string id = "arg_" + std::to_string(F.arg_size() + memCount++);
      ids[V] = id;
      if (!isa<Function>(V))
        memories[id] = V->getName();
      return id;
    }
    std::string text;
    raw_string_ostream os(text);
    V->printAsOperand(os, true);
    return "const:" + text;
  }

  Object instruction(Instruction &I) {
    auto *B = I.getParent();
    auto tag = [&](StringRef name, std::string id) {
      I.setMetadata(name, MDNode::get(C, MDString::get(C, id)));
    };
    tag("sg.op", ids[&I]);
    if (I.isTerminator())
      tag("sg.bb", ids[B]);
    Array inputs, incoming;
    for (auto &U : I.operands()) {
      if (isa<BasicBlock>(U) || isa<MetadataAsValue>(U))
        continue;
      inputs.push_back(token(U.get()));
    }
    if (auto *phi = dyn_cast<PHINode>(&I))
      for (unsigned i = 0; i < phi->getNumIncomingValues(); ++i)
        incoming.push_back(Object{{"bb", ids[phi->getIncomingBlock(i)]},
                                  {"value", token(phi->getIncomingValue(i))}});
    Type *type = I.getType();
    if (auto *S = dyn_cast<StoreInst>(&I))
      type = S->getValueOperand()->getType();
    unsigned width = type->isSized() ? layout.getTypeSizeInBits(type).getKnownMinValue() : 0;
    auto *cmp = dyn_cast<CmpInst>(&I);
    // Only unflagged integer arithmetic is eligible for commoning/speculation.
    bool plain = I.getRawSubclassOptionalData() == 0 && I.getType()->isIntegerTy();
    return Object{{"id", ids[&I]},
                  {"bb", ids[B]},
                  {"opcode", I.getOpcodeName()},
                  {"bitwidth", width},
                  {"inputs", std::move(inputs)},
                  {"output", I.getType()->isVoidTy() ? json::Value(nullptr) : json::Value(ids[&I])},
                  {"is_phi", isa<PHINode>(I)},
                  {"phi_incoming", std::move(incoming)},
                  {"comparison", cmp ? CmpInst::getPredicateName(cmp->getPredicate()) : ""},
                  {"plain", plain},
                  {"line", I.getDebugLoc() ? I.getDebugLoc().getLine() : 0},
                  {"volatile", I.isVolatile() || I.isAtomic()}};
  }

  struct Affine {
    std::string base;
    int64_t offset = 0;
    std::map<const Loop *, int64_t> steps;
  };

  bool decompose(const SCEV *S, Affine &out, int64_t scale = 1) {
    if (auto *C = dyn_cast<SCEVConstant>(S)) {
      if (!C->getAPInt().isSignedIntN(64))
        return false;
      __int128 delta = (__int128)C->getAPInt().getSExtValue() * scale;
      __int128 next = (__int128)out.offset + delta;
      if (next < INT64_MIN || next > INT64_MAX)
        return false;
      out.offset = (int64_t)next;
      return true;
    }
    if (auto *Add = dyn_cast<SCEVAddExpr>(S)) {
      for (const SCEV *Op : Add->operands())
        if (!decompose(Op, out, scale))
          return false;
      return true;
    }
    if (auto *AR = dyn_cast<SCEVAddRecExpr>(S)) {
      if (!AR->isAffine())
        return false;
      auto *StepC = dyn_cast<SCEVConstant>(AR->getStepRecurrence(*sePtr));
      if (!StepC || !StepC->getAPInt().isSignedIntN(64))
        return false;
      __int128 step = (__int128)StepC->getAPInt().getSExtValue() * scale;
      __int128 next = (__int128)out.steps[AR->getLoop()] + step;
      if (next < INT64_MIN || next > INT64_MAX)
        return false;
      out.steps[AR->getLoop()] = (int64_t)next;
      return decompose(AR->getStart(), out, scale);
    }
    if (auto *Mul = dyn_cast<SCEVMulExpr>(S)) {
      if (Mul->getNumOperands() != 2)
        return false;
      auto *C = dyn_cast<SCEVConstant>(Mul->getOperand(0));
      const SCEV *Other = Mul->getOperand(1);
      if (!C) {
        C = dyn_cast<SCEVConstant>(Mul->getOperand(1));
        Other = Mul->getOperand(0);
      }
      if (!C || !C->getAPInt().isSignedIntN(64))
        return false;
      __int128 k = (__int128)C->getAPInt().getSExtValue() * scale;
      if (k < INT64_MIN || k > INT64_MAX)
        return false;
      Affine sub;
      if (!decompose(Other, sub, (int64_t)k) || !sub.base.empty())
        return false;
      __int128 next = (__int128)out.offset + sub.offset;
      if (next < INT64_MIN || next > INT64_MAX)
        return false;
      out.offset = (int64_t)next;
      for (auto &kv : sub.steps) {
        __int128 s = (__int128)out.steps[kv.first] + kv.second;
        if (s < INT64_MIN || s > INT64_MAX)
          return false;
        out.steps[kv.first] = (int64_t)s;
      }
      return true;
    }
    if (auto *Cast = dyn_cast<SCEVPtrToIntExpr>(S)) {
      return decompose(Cast->getOperand(), out, scale);
    }
    if (auto *Cast = dyn_cast<SCEVSignExtendExpr>(S)) {
      auto *AR = dyn_cast<SCEVAddRecExpr>(Cast->getOperand());
      if (AR && AR->getNoWrapFlags(SCEV::FlagNSW))
        return decompose(AR, out, scale);
      return false;
    }
    if (auto *Cast = dyn_cast<SCEVZeroExtendExpr>(S)) {
      auto *AR = dyn_cast<SCEVAddRecExpr>(Cast->getOperand());
      if (AR && AR->getNoWrapFlags(SCEV::FlagNUW))
        return decompose(AR, out, scale);
      return false;
    }
    if (auto *U = dyn_cast<SCEVUnknown>(S)) {
      if (scale != 1 || !out.base.empty())
        return false;
      llvm::Value *V = U->getValue();
      while (auto *Cast = dyn_cast<CastInst>(V)) {
        if (isa<PtrToIntInst, BitCastInst, AddrSpaceCastInst>(Cast))
          V = Cast->getOperand(0);
        else
          break;
      }
      if (ids.count(V) && memories.find(ids.at(V)) != memories.end()) {
        out.base = ids.at(V);
        return true;
      }
    }
    return false;
  }

  ScalarEvolution *sePtr = nullptr;

  Object analyzeAccess(Instruction &I) {
    llvm::Value *ptr = nullptr;
    Type *valTy = nullptr;
    if (auto *L = dyn_cast<LoadInst>(&I)) {
      ptr = L->getPointerOperand();
      valTy = L->getType();
    } else if (auto *S = dyn_cast<StoreInst>(&I)) {
      ptr = S->getPointerOperand();
      valTy = S->getValueOperand()->getType();
    } else {
      return Object{};
    }
    bool lightAddr = isa<IntToPtrInst>(ptr);
    llvm::Value *exprVal = lightAddr ? cast<IntToPtrInst>(ptr)->getOperand(0) : ptr;
    int64_t elemBytes =
        valTy->isSized() ? (int64_t)layout.getTypeAllocSize(valTy).getKnownMinValue() : 0;
    Affine info;
    bool ok = sePtr && sePtr->isSCEVable(exprVal->getType()) &&
              decompose(sePtr->getSCEV(exprVal), info) && !info.base.empty();
    bool elemIndexed = lightAddr;
    if (ok && !lightAddr && elemBytes > 0) {
      bool divisible = (info.offset % elemBytes == 0);
      for (auto &kv : info.steps)
        if (kv.second % elemBytes != 0)
          divisible = false;
      if (divisible) {
        info.offset /= elemBytes;
        for (auto &kv : info.steps)
          kv.second /= elemBytes;
        elemIndexed = true;
      }
    }
    Array terms;
    if (ok) {
      for (auto &kv : info.steps)
        if (kv.second != 0)
          terms.push_back(Object{{"loop_header", ids[kv.first->getHeader()]},
                                 {"step", kv.second}});
    }
    return Object{{"affine", ok},
                  {"base", ok ? json::Value(info.base) : json::Value(nullptr)},
                  {"offset", ok ? info.offset : 0},
                  {"element_indexed", elemIndexed},
                  {"element_bytes", elemBytes},
                  {"terms", std::move(terms)}};
  }

  Object run() {
    Array blocks, ops, trips;
    Object accesses;
    TargetLibraryInfoImpl impl(Triple(F.getParent()->getTargetTriple()));
    TargetLibraryInfo tli(impl);
    AssumptionCache ac(F);
    ScalarEvolution se(F, tli, ac, dom, loops);
    sePtr = &se;
    for (auto &B : F) {
      Array succs, opIds;
      for (auto *S : successors(&B))
        succs.push_back(ids[S]);
      for (auto &I : B)
        if (hardware(I)) {
          ops.push_back(instruction(I));
          opIds.push_back(ids[&I]);
          if (isa<LoadInst, StoreInst>(I))
            accesses[ids[&I]] = analyzeAccess(I);
        }
      auto *node = dom.getNode(&B);
      auto *parent = node ? node->getIDom() : nullptr;
      blocks.push_back(Object{
          {"id", ids[&B]},
          {"orig_label", B.getName()},
          {"op_ids", std::move(opIds)},
          {"succs", std::move(succs)},
          {"dom_parent", parent ? json::Value(ids[parent->getBlock()]) : json::Value(nullptr)}});
    }
    for (Loop *L : loops.getLoopsInPreorder()) {
      Array body, latches, exiting;
      for (auto &B : F)
        if (L->contains(&B)) {
          body.push_back(ids[&B]);
          if (L->isLoopLatch(&B))
            latches.push_back(ids[&B]);
          if (L->isLoopExiting(&B))
            exiting.push_back(ids[&B]);
        }
      trips.push_back(Object{{"header_bb", ids[L->getHeader()]},
                             {"body_bbs", std::move(body)},
                             {"latch_bbs", std::move(latches)},
                             {"exiting_bbs", std::move(exiting)},
                             {"trip_count_est", se.getSmallConstantTripCount(L)}});
    }
    return Object{{"blocks", std::move(blocks)},
                  {"ops", std::move(ops)},
                  {"roots", std::move(memories)},
                  {"loops", std::move(trips)},
                  {"accesses", std::move(accesses)}};
  }
};

int main(int argc, char **argv) {
  if (argc != 4)
    return 1;
  LLVMContext context;
  SMDiagnostic diag;
  auto mod = parseIRFile(argv[1], diag, context);
  if (!mod) {
    diag.print(argv[0], errs());
    return 1;
  }
  auto *top = findTop(*mod, argv[2]);
  if (!top) {
    errs() << "missing or ambiguous top function\n";
    return 1;
  }
  for (auto &B : *top) {
    if (!isa<BranchInst, ReturnInst>(B.getTerminator())) {
      errs() << "unsupported terminator (require br or ret)\n";
      return 1;
    }
  }
  auto data = Extractor(*top).run();
  if (verifyModule(*mod, &errs()))
    return 1;
  std::error_code ec;
  raw_fd_ostream out(argv[3], ec);
  if (ec)
    return 1;
  mod->print(out, nullptr);
  outs() << json::Value(std::move(data));
}
