#include "HI_OperationScheduling.h"
#include "HI_PipelineValueLifetime.h"

#include "llvm/Analysis/ConstantFolding.h"
#include "llvm/Analysis/LoopInfo.h"
#include "llvm/Analysis/ScalarEvolutionExpressions.h"
#include "llvm/IR/CFG.h"
#include "llvm/IR/IntrinsicInst.h"
#include "llvm/IR/Instructions.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/raw_ostream.h"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdlib>
#include <functional>
#include <map>
#include <set>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

using namespace llvm;
using namespace light_hls::backend;

namespace
{

bool isIgnoredIntrinsic(const Instruction &instruction)
{
    if (isa<DbgInfoIntrinsic>(instruction))
        return true;
    const auto *call = dyn_cast<CallBase>(&instruction);
    if (!call)
        return false;
    const Function *callee = call->getCalledFunction();
    if (!callee || !callee->isIntrinsic())
        return false;
    return callee->getIntrinsicID() == Intrinsic::lifetime_start ||
           callee->getIntrinsicID() == Intrinsic::lifetime_end;
}

bool isDatapathInstruction(const Instruction &instruction)
{
    return !isa<PHINode>(instruction) && !isa<AllocaInst>(instruction) &&
           !instruction.isTerminator() &&
           !isIgnoredIntrinsic(instruction);
}

const MemoryObject *findMemoryObject(const HLSBackendContext &context,
                                     const std::string &name)
{
    for (const MemoryObject &memory : context.memoryObjects)
    {
        if (memory.name == name)
            return &memory;
    }
    return nullptr;
}

std::vector<unsigned> accessBanks(const MemoryObject &memory,
                                  const MemoryAccessInfo &access)
{
    if (!access.possibleBanks.empty())
        return access.possibleBanks;
    std::vector<unsigned> banks;
    for (unsigned bank = 0; bank < memory.banks; ++bank)
        banks.push_back(bank);
    return banks;
}

Expected<std::vector<int>> readExperimentalSchedule(const char *path)
{
    if (!path)
        return std::vector<int>{};
    auto buffer = MemoryBuffer::getFile(path);
    if (!buffer)
        return errorCodeToError(buffer.getError());
    auto parsed = json::parse((*buffer)->getBuffer());
    if (!parsed)
        return parsed.takeError();
    const auto *array = parsed->getAsArray();
    if (!array)
        return createStringError(inconvertibleErrorCode(), "expected an array of start cycles");
    std::vector<int> starts;
    for (const json::Value &entry : *array)
    {
        auto cycle = entry.getAsInteger();
        if (!cycle || *cycle < 0 || *cycle > 100000)
            return createStringError(inconvertibleErrorCode(), "start cycle must be an integer in [0, 100000]");
        starts.push_back(static_cast<int>(*cycle));
    }
    return starts;
}

std::string exportExperimentalGraph(const char *path, const HLSBackendContext &context,
                                    const BlockSchedule &block)
{
    json::Array nodes, edges;
    json::Object ports;
    std::map<const Instruction *, unsigned> ids;
    for (const InstructionSchedule &operation : block.instructions)
    {
        const unsigned id = ids.size();
        ids.emplace(operation.instruction, id);
        for (const Use &operand : operation.instruction->operands())
            if (auto source = ids.find(dyn_cast<Instruction>(operand.get()));
                source != ids.end() && source->second != id)
                edges.push_back(json::Array{source->second, id});

        json::Array resources;
        auto access = context.memoryAccesses.find(operation.instruction);
        if (access != context.memoryAccesses.end())
        {
            const MemoryObject &memory = *findMemoryObject(context, access->second.memory);
            if (!memory.hasCombinationalScalarReads())
                for (unsigned bank : accessBanks(memory, access->second))
                {
                    const std::string key = memory.name + ":" + std::to_string(bank);
                    ports[key] = memory.ports;
                    resources.push_back(key);
                }
        }
        nodes.push_back(json::Object{{"opcode", operation.opcode},
                                    {"latency", operation.latency},
                                    {"resources", std::move(resources)},
                                    {"native_start", operation.startCycle}});
    }
    const auto *ret = cast<ReturnInst>(block.block->getTerminator());
    auto returned = ids.find(dyn_cast_or_null<Instruction>(ret->getReturnValue()));
    std::error_code error;
    raw_fd_ostream output(path, error, sys::fs::OF_Text);
    if (error)
        return error.message();
    output << json::Value(json::Object{
        {"nodes", std::move(nodes)}, {"edges", std::move(edges)},
        {"ports", std::move(ports)}, {"return_node", returned == ids.end() ? -1 : int(returned->second)},
        {"native_cycles", block.executionLatency}}) << '\n';
    output.close();
    if (output.has_error())
    {
        error = output.error();
        output.clear_error();
        return error.message();
    }
    return {};
}

unsigned getResultWidth(const Instruction &instruction)
{
    return scalarBitWidth(instruction.getType());
}

void discoverHardwareConstants(HLSBackendContext &context)
{
    context.constantValues.clear();
    bool changed = true;
    while (changed)
    {
        changed = false;
        for (BasicBlock &block : *context.top)
            for (Instruction &instruction : block)
            {
                if (!instruction.getType()->isIntegerTy() || isa<PHINode>(instruction) ||
                    instruction.mayHaveSideEffects() || isBackendLoad(&instruction) ||
                    context.constantValues.count(&instruction))
                    continue;
                ConstantInt *constant = nullptr;
                if (const auto *pointerCast = dyn_cast<PtrToIntInst>(&instruction))
                {
                    const auto provenance = context.addressProvenance.find(pointerCast);
                    // Memory interfaces use object-relative element offsets,
                    // not host addresses. Only a proven root has offset zero.
                    if (provenance != context.addressProvenance.end())
                        for (const MemoryObject &memory : context.memoryObjects)
                            if (memory.base == provenance->second &&
                                pointerCast->getPointerOperand()->stripPointerCasts() == memory.base)
                                constant = ConstantInt::get(cast<IntegerType>(instruction.getType()), 0);
                }
                else
                {
                    SmallVector<Constant *, 4> operands;
                    for (const Use &operand : instruction.operands())
                    {
                        Constant *known = dyn_cast<ConstantInt>(operand.get());
                        const auto folded = context.constantValues.find(operand.get());
                        if (!known && folded != context.constantValues.end())
                            known = const_cast<ConstantInt *>(folded->second);
                        if (!known)
                            break;
                        operands.push_back(known);
                    }
                    if (!operands.empty() && operands.size() == instruction.getNumOperands())
                        constant = dyn_cast_or_null<ConstantInt>(ConstantFoldInstOperands(
                            &instruction, operands, context.module->getDataLayout()));
                }
                if (constant)
                {
                    context.constantValues[&instruction] = constant;
                    changed = true;
                }
            }
    }
}

int getLatency(const HLSBackendContext &context, const Instruction &instruction)
{
    if (isFloatingOperator(instruction))
        return floatingLatency(instruction);
    if (context.combinationalValues.count(&instruction) ||
        isa<GetElementPtrInst>(instruction) || isa<IntToPtrInst>(instruction) ||
        isa<AddrSpaceCastInst>(instruction))
        return 0;
    if (isBackendLoad(&instruction))
    {
        auto access = context.memoryAccesses.find(&instruction);
        if (access != context.memoryAccesses.end())
        {
            const MemoryObject *memory =
                findMemoryObject(context, access->second.memory);
            if (memory)
            {
                bool forwarded = context.forwardedLoads.count(&instruction) != 0;
                for (const LoopPipelineInfo &pipeline : context.pipelineRegions)
                    forwarded |= pipeline.forwardedLoads.count(&instruction) != 0;
                return static_cast<int>(memory->readLatency + (forwarded ? 0 : 1));
            }
        }
        return 2;
    }
    if (isBackendStore(&instruction))
        return 1;
    if (isa<ICmpInst>(instruction) || isa<SelectInst>(instruction) ||
        isa<CastInst>(instruction) || isa<FreezeInst>(instruction))
    {
        return 1;
    }
    auto model = context.latencyModel.find(&instruction);
    if (model == context.latencyModel.end())
        return 1;
    return std::max(1, std::min(model->second, 64));
}

// In the experiment the agent only ranks operations. The ordinary allocator still
// determines starts, bank conflicts, load forwarding and control/PHI timing.
using OrderWeights = std::array<int, 4>;

Expected<OrderWeights> readOrderWeights(StringRef text)
{
    auto parsed = json::parse(text);
    if (!parsed)
        return parsed.takeError();
    const auto *array = parsed->getAsArray();
    OrderWeights weights{};
    if (!array || array->size() != weights.size())
        return createStringError(inconvertibleErrorCode(), "expected four priority weights");
    for (size_t i = 0; i < weights.size(); ++i)
    {
        auto value = (*array)[i].getAsInteger();
        if (!value || *value < -64 || *value > 64)
            return createStringError(inconvertibleErrorCode(), "expected integer weights in [-64,64]");
        weights[i] = static_cast<int>(*value);
    }
    return weights;
}

std::vector<Instruction *> allocationOrder(BasicBlock &block, const HLSBackendContext &context,
                                           const OrderWeights *weights)
{
    std::vector<Instruction *> ops;
    for (Instruction &op : block)
        if (isDatapathInstruction(op) && !context.constantValues.count(&op))
            ops.push_back(&op);
    if (!weights || ops.size() < 2)
        return ops;

    std::map<const Instruction *, unsigned> ids;
    std::vector<std::vector<unsigned>> children(ops.size());
    std::vector<unsigned> indegree(ops.size());
    std::vector<unsigned> readsSinceBarrier;
    unsigned lastBarrier = ops.size();
    for (unsigned i = 0; i < ops.size(); ++i)
    {
        Instruction *op = ops[i];
        std::set<unsigned> predecessors;
        for (const Use &use : op->operands())
            if (auto it = ids.find(dyn_cast<Instruction>(use.get())); it != ids.end())
                predecessors.insert(it->second);
        ids.emplace(op, i);
        auto access = context.memoryAccesses.find(op);
        if (access != context.memoryAccesses.end() || op->mayReadOrWriteMemory() || op->mayHaveSideEffects())
        {
            // Reorder ordinary known reads only. All stores, FIFO/volatile/atomic
            // accesses and unknown effects keep their original order w.r.t. memory.
            const auto *load = dyn_cast<LoadInst>(op);
            const bool movableRead = load && load->isSimple() && access != context.memoryAccesses.end()
                                      && !access->second.isFIFO && !access->second.isWrite;
            if (lastBarrier < ops.size())
                predecessors.insert(lastBarrier);
            if (movableRead)
                readsSinceBarrier.push_back(i);
            else
            {
                predecessors.insert(readsSinceBarrier.begin(), readsSinceBarrier.end());
                readsSinceBarrier.clear();
                lastBarrier = i;
            }
        }
        indegree[i] = predecessors.size();
        for (unsigned pred : predecessors)
            children[pred].push_back(i);
    }
    std::vector<int> tail(ops.size()), requests(ops.size());
    std::vector<long long> score(ops.size());
    std::set<std::pair<long long, unsigned>> ready;
    for (size_t i = ops.size(); i-- > 0;)
    {
        for (unsigned child : children[i])
        {
            tail[i] = std::max(tail[i], tail[child]);
            requests[i] = std::max(requests[i], requests[child]);
        }
        int latency = getLatency(context, *ops[i]);
        tail[i] += latency;
        requests[i] += context.memoryAccesses.count(ops[i]) != 0;
        score[i] = 1LL * (*weights)[0] * tail[i] + 1LL * (*weights)[1] * requests[i] +
                   1LL * (*weights)[2] * static_cast<int>(children[i].size()) + (*weights)[3] * latency;
        if (!indegree[i])
            ready.emplace(-score[i], i);
    }
    std::vector<Instruction *> ordered;
    ordered.reserve(ops.size());
    while (!ready.empty())
    {
        unsigned i = ready.begin()->second;
        ready.erase(ready.begin());
        ordered.push_back(ops[i]);
        for (unsigned child : children[i])
            if (!--indegree[child])
                ready.emplace(-score[child], child);
    }
    return ordered;
}

bool canForwardMemoryResponse(const HLSBackendContext &context,
                               const Instruction &instruction,
                               bool pipelineAddressLifetime = false)
{
    if (!isBackendLoad(&instruction))
        return false;
    const auto access = context.memoryAccesses.find(&instruction);
    if (access == context.memoryAccesses.end())
        return false;
    const MemoryObject *memory = findMemoryObject(context, access->second.memory);
    if (!memory)
        return false;
    // Internal acyclic FWFT consumers may sample the head in their accepting
    // operation. The wrapper gates pop and every simultaneous effect together.
    const bool acceptingFIFOHead = memory->fifoReadOnRequest &&
        context.configuration.rtlClockEnable && context.pipelineRegions.empty();
    return acceptingFIFOHead || memory->hasCombinationalScalarReads() || (memory->readLatency == 1 &&
        (memory->banks == 1 || access->second.possibleBanks.size() == 1 || pipelineAddressLifetime));
}

const PHINode *ordinaryFeedbackPhi(const HLSBackendContext &context,
                                   const Instruction &instruction,
                                   const LoopInfo &loops)
{
    const auto *update = dyn_cast<BinaryOperator>(&instruction);
    if (!update || (update->getOpcode() != Instruction::Add &&
                    update->getOpcode() != Instruction::Sub))
        return nullptr;
    const auto *phi = dyn_cast<PHINode>(update->getOperand(0));
    const auto *step = dyn_cast<ConstantInt>(update->getOperand(1));
    if (!phi && update->getOpcode() == Instruction::Add)
    {
        phi = dyn_cast<PHINode>(update->getOperand(1));
        step = dyn_cast<ConstantInt>(update->getOperand(0));
    }
    const BasicBlock *block = instruction.getParent();
    if (!phi || !step ||
        phi->getNumIncomingValues() != 2 ||
        phi->getBasicBlockIndex(block) < 0 ||
        phi->getIncomingValueForBlock(block) != update)
        return nullptr;
    const Loop *loop = loops.getLoopFor(block);
    const auto *branch = dyn_cast<BranchInst>(block->getTerminator());
    if (!loop || loop->getHeader() != phi->getParent() ||
        loop->getLoopLatch() != block || !branch || !branch->isConditional() ||
        ((branch->getSuccessor(0) == phi->getParent()) ==
         (branch->getSuccessor(1) == phi->getParent())))
        return nullptr;
    for (const LoopPipelineInfo &pipeline : context.pipelineRegions)
        if (pipeline.header == block || pipeline.header == phi->getParent() ||
            std::find(pipeline.blocks.begin(), pipeline.blocks.end(), block) !=
                pipeline.blocks.end() ||
            std::find(pipeline.blocks.begin(), pipeline.blocks.end(), phi->getParent()) !=
                pipeline.blocks.end())
            return nullptr;
    // The header PHI remains held throughout the loop body, including nested
    // loops and memory requests. Only the unique latch samples its next value.
    return phi;
}

bool ordinaryExitExpression(const Instruction &instruction, const LoopInfo &loops,
                            const HLSBackendContext &context, std::set<const PHINode *> &roots)
{
    const BasicBlock *block = instruction.getParent();
    const Loop *loop = loops.getLoopFor(block);
    const auto *branch = dyn_cast<BranchInst>(block->getTerminator());
    if (!loop || loop->getHeader() != block || loop->getNumBlocks() != 1 ||
        !branch || !branch->isConditional() ||
        ((branch->getSuccessor(0) == block) == (branch->getSuccessor(1) == block)))
        return false;
    const BasicBlock *exit = branch->getSuccessor(branch->getSuccessor(0) == block ? 1 : 0);
    if (!isa<ReturnInst>(exit->getTerminator()) ||
        std::any_of(context.pipelineRegions.begin(), context.pipelineRegions.end(),
            [&](const LoopPipelineInfo &pipeline) {
                return pipeline.header == block ||
                    std::find(pipeline.blocks.begin(), pipeline.blocks.end(), block) != pipeline.blocks.end();
            }))
        return false;
    bool escapes = false;
    for (const User *user : instruction.users())
    {
        const auto *consumer = dyn_cast<Instruction>(user);
        if (!consumer || isa<PHINode>(consumer))
            return false;
        if (isa<DbgInfoIntrinsic>(consumer) || consumer->getParent() == block)
            continue;
        if (consumer->getParent() != exit)
            return false;
        escapes = true;
    }
    if (!escapes)
        return false;
    std::set<const Value *> visited;
    std::function<bool(const Value *)> stable = [&](const Value *value) {
        if (!visited.insert(value).second)
            return true;
        if (isa<ConstantInt>(value) || isa<Argument>(value) || context.constantValues.count(value))
            return value->getType()->isIntegerTy();
        const auto *producer = dyn_cast<Instruction>(value);
        if (!producer || producer->getParent() != block || !producer->getType()->isIntegerTy())
            return false;
        if (const auto *phi = dyn_cast<PHINode>(producer))
        {
            if (phi->getNumIncomingValues() != 2 || phi->getBasicBlockIndex(block) < 0)
                return false;
            roots.insert(phi);
            return true;
        }
        if (!(isa<BinaryOperator>(producer) || isa<CastInst>(producer) ||
              isa<ICmpInst>(producer) || isa<SelectInst>(producer) || isa<FreezeInst>(producer)))
            return false;
        return std::all_of(producer->op_begin(), producer->op_end(),
            [&](const Use &operand) { return stable(operand.get()); });
    };
    return stable(&instruction);
}

double backedgeExpressionDelay(const HLSBackendContext &context,
                               const Instruction &instruction,
                               std::map<const Instruction *, double> &cache);

struct ChainPolicy
{
    unsigned periodPercent = 70;
    bool cutOnlyOverflowing = false;
    unsigned maxFanout = 0;
};

Expected<ChainPolicy> readChainPolicy(StringRef input)
{
    auto parsed = json::parse(input);
    if (!parsed)
        return parsed.takeError();
    const auto *fields = parsed->getAsArray();
    if (fields && fields->size() == 3)
    {
        auto percent = (*fields)[0].getAsInteger();
        auto selective = (*fields)[1].getAsBoolean();
        auto fanout = (*fields)[2].getAsInteger();
        if (percent && *percent >= 55 && *percent <= 95 && selective &&
            fanout && *fanout >= 0 && *fanout <= 8)
            return ChainPolicy{static_cast<unsigned>(*percent), *selective,
                               static_cast<unsigned>(*fanout)};
    }
    return createStringError(inconvertibleErrorCode(),
        "expected [period percent 55..95, selective cuts boolean, fanout limit 0..8]");
}

// Ordinary-block IDs follow the original IR traversal. LLVM pointers and names
// never cross the policy boundary.
struct ChainNode
{
    Instruction *op;
    unsigned block, depth;
    double delay;
    bool wiring, arithmetic, known, zeroLatency, local, exit, admissible;
    const PHINode *feedback;
    std::set<const PHINode *> roots;
    std::vector<unsigned> operands, users;
};

constexpr double maxChainDelay = 9.5;

std::string writeChainGraph(const char *path, const std::vector<ChainNode> &nodes, double period)
{
    json::Array graph;
    std::vector<unsigned> remaining(nodes.size());
    // Within one basic block, SSA definitions precede uses (PHIs are excluded).
    for (size_t i = nodes.size(); i-- > 0;)
        for (unsigned user : nodes[i].users)
            remaining[i] = std::max(remaining[i], 1 + remaining[user]);
    for (unsigned i = 0; i < nodes.size(); ++i)
    {
        const auto &n = nodes[i];
        json::Array widths, operands, users;
        for (const Use &operand : n.op->operands())
            widths.push_back(scalarBitWidth(operand->getType()));
        for (auto pred : n.operands)
            operands.push_back(pred);
        for (auto succ : n.users)
            users.push_back(succ);
        graph.push_back(json::Object{{"id", i}, {"block_index", n.block}, {"loop_depth", n.depth},
            {"opcode", n.op->getOpcodeName()}, {"bit_width", getResultWidth(*n.op)},
            {"operand_widths", std::move(widths)}, {"is_wiring", n.wiring}, {"is_arithmetic", n.arithmetic},
            {"delay_ns", n.delay}, {"known_delay", n.known}, {"zero_latency", n.zeroLatency},
            {"local_users", n.local}, {"exit_expression", n.exit}, {"has_feedback", n.feedback != nullptr},
            {"num_uses", n.op->getNumUses()}, {"admissible", n.admissible}, {"operands", std::move(operands)},
            {"users", std::move(users)}, {"remaining_ops_to_sink", remaining[i]}});
    }
    std::error_code ec;
    raw_fd_ostream out(path, ec, sys::fs::OF_Text);
    if (ec)
        return ec.message();
    out << json::Value(json::Object{{"clock_period_ns", period}, {"default_budget_ns", period * 0.7},
        {"max_safe_budget_ns", maxChainDelay}, {"nodes", std::move(graph)}}) << '\n';
    out.close();
    if (out.has_error())
    {
        ec = out.error();
        out.clear_error();
    }
    return ec ? ec.message() : "";
}

struct ChainDecisions
{
    std::set<unsigned> ids;
    double exitBudget = 7.0;
};

Expected<ChainDecisions> readChainDecisions(const char *path, const std::vector<ChainNode> &nodes)
{
    auto buffer = MemoryBuffer::getFile(path);
    if (!buffer)
        return errorCodeToError(buffer.getError());
    auto parsed = json::parse((*buffer)->getBuffer());
    if (!parsed)
        return parsed.takeError();
    auto fail = [](const char *message) { return createStringError(inconvertibleErrorCode(), "%s", message); };
    const auto *obj = parsed->getAsObject();
    if (!obj || !obj->getArray("combinational_ids") ||
        obj->size() != (obj->get("exit_budget_ns") ? 2u : 1u))
        return fail("expected combinational_ids and optional exit_budget_ns");
    ChainDecisions result;
    if (obj->get("exit_budget_ns"))
    {
        auto budget = obj->getNumber("exit_budget_ns");
        if (!budget || !std::isfinite(*budget) || *budget < 5.0 || *budget > maxChainDelay)
            return fail("exit_budget_ns must be in [5.0, 9.5]");
        result.exitBudget = *budget;
    }
    for (const auto &entry : *obj->getArray("combinational_ids"))
    {
        auto id = entry.getAsUINT64();
        if (!id || *id >= nodes.size())
            return fail("candidate ID outside ordinary-block graph");
        if (!nodes[*id].admissible)
            return fail("inadmissible candidate ID");
        if (!result.ids.insert(*id).second)
            return fail("duplicate candidate ID");
    }
    std::vector<double> arrival(nodes.size());
    std::vector<unsigned> state(nodes.size());
    std::function<Error(unsigned)> visit = [&](unsigned id) -> Error {
        if (state[id] == 2)
            return Error::success();
        if (state[id] == 1)
            return fail("cycle in selected chain");
        state[id] = 1;
        double input = 0;
        for (unsigned pred : nodes[id].operands)
            if (result.ids.count(pred))
            {
                if (auto error = visit(pred))
                    return error;
                input = std::max(input, arrival[pred]);
            }
        arrival[id] = input + nodes[id].delay;
        if (arrival[id] > maxChainDelay)
            return fail("selected path exceeds 9.5 ns");
        state[id] = 2;
        return Error::success();
    };
    for (unsigned id : result.ids)
        if (auto error = visit(id))
            return std::move(error);
    return result;
}

template<bool programmable>
void selectChains(HLSBackendContext &context, const LoopInfo &loops,
                  const ChainPolicy &policy, const char *graphPath, const char *decisionsPath)
{
    std::conditional_t<programmable, std::vector<ChainNode>, std::nullptr_t> nodes{};
    unsigned blockIndex = 0;
    context.combinationalValues.clear();
    context.ordinaryFeedbackValues.clear();
    context.ordinaryLiveOutExpressionRoots.clear();
    std::vector<std::pair<const Instruction *, std::set<const PHINode *>>> exitExpressions;
    const double defaultBudget = context.configuration.clockPeriodNs * 0.7;
    double policyBudget = context.configuration.clockPeriodNs * (policy.periodPercent / 100.0);
    std::map<const Instruction *, double> pathDelay;
    for (BasicBlock &block : *context.top)
    {
        const bool pipelined = std::any_of(context.pipelineRegions.begin(), context.pipelineRegions.end(),
            [&](const LoopPipelineInfo &region) {
                return region.header == &block || std::find(region.blocks.begin(), region.blocks.end(),
                                                           &block) != region.blocks.end();
            });
        const double budget = pipelined ? defaultBudget : policyBudget;
        for (Instruction &instruction : block)
        {
            const bool wiring = isa<CastInst>(instruction) ||
                                isa<ExtractElementInst, InsertElementInst>(instruction) ||
                                isa<FreezeInst>(instruction);
            const bool arithmetic = isa<BinaryOperator>(instruction) ||
                                    isa<ICmpInst>(instruction) ||
                                    isa<SelectInst>(instruction);
            if (!scalarBitWidth(instruction.getType()) || isFloatingOperator(instruction) ||
                (!wiring && !arithmetic))
                continue;
            const PHINode *feedback = ordinaryFeedbackPhi(context, instruction, loops);
            std::set<const PHINode *> heldRoots;
            const bool exitExpression = ordinaryExitExpression(instruction, loops, context, heldRoots);
            const auto model = context.delayModel.find(&instruction);
            double delay = wiring ? 0.0 : budget;
            if (!wiring && model != context.delayModel.end() &&
                std::isfinite(model->second) && model->second >= 0)
                delay = model->second;
            // Reserve routing and control slack; unknown operators retain a register.
            const bool known = wiring || (model != context.delayModel.end() &&
                std::isfinite(model->second) && model->second >= 0);
            double inputDelay = 0;
            for (const Use &operand : instruction.operands())
                if (const auto *producer = dyn_cast<Instruction>(operand.get()))
                    inputDelay = std::max(inputDelay, pathDelay[producer]);
            if (inputDelay + delay > budget)
            {
                inputDelay = 0;
                for (const Use &operand : instruction.operands())
                    if (const auto *producer = dyn_cast<Instruction>(operand.get()))
                    {
                        if (!pipelined && policy.cutOnlyOverflowing &&
                            pathDelay[producer] + delay <= budget)
                        {
                            inputDelay = std::max(inputDelay, pathDelay[producer]);
                            continue;
                        }
                        context.combinationalValues.erase(producer);
                        pathDelay[producer] = 0;
                    }
            }
            const bool localUsers = std::all_of(
                instruction.user_begin(), instruction.user_end(),
                [&](const User *user) {
                    const auto *consumer = dyn_cast<Instruction>(user);
                    return consumer && (isa<DbgInfoIntrinsic>(consumer) || consumer == feedback ||
                        (consumer->getParent() == &block &&
                         !isa<PHINode>(consumer)));
                });
            const auto latency = context.latencyModel.find(&instruction);
            if constexpr (programmable)
                if (!pipelined)
                {
                    const bool zero = latency != context.latencyModel.end() && latency->second == 0;
                    nodes.push_back({&instruction, blockIndex, loops.getLoopDepth(&block), delay,
                        wiring, arithmetic, known, zero, localUsers, exitExpression,
                        known && (localUsers || exitExpression) && (wiring || zero),
                        feedback, heldRoots, {}, {}});
                }
            const bool cutFanout = !pipelined && policy.maxFanout && arithmetic &&
                                   instruction.getNumUses() > policy.maxFanout;
            if (!cutFanout && known && (localUsers || exitExpression) && inputDelay + delay <= budget &&
                (wiring || (latency != context.latencyModel.end() &&
                            latency->second == 0)))
            {
                context.combinationalValues.insert(&instruction);
                if (feedback)
                    context.ordinaryFeedbackValues[&instruction] = feedback;
                pathDelay[&instruction] = inputDelay + delay;
                if (exitExpression)
                    exitExpressions.emplace_back(&instruction, std::move(heldRoots));
            }
        }
        if constexpr (programmable)
            ++blockIndex;
    }
    if constexpr (programmable)
    {
        std::map<const Value *, unsigned> ids;
        for (unsigned i = 0; i < nodes.size(); ++i)
            ids.emplace(nodes[i].op, i);
        for (unsigned i = 0; i < nodes.size(); ++i)
            for (const Use &operand : nodes[i].op->operands())
                if (auto it = ids.find(operand.get()); it != ids.end())
                {
                    nodes[i].operands.push_back(it->second);
                    auto &src = nodes[it->second];
                    if (src.block == nodes[i].block && (src.users.empty() || src.users.back() != i))
                        src.users.push_back(i);
                }
        if (graphPath)
        {
            auto error = writeChainGraph(graphPath, nodes, context.configuration.clockPeriodNs);
            if (!error.empty())
            {
                context.addError("EXPERIMENT_CHAIN_GRAPH", error);
                return;
            }
        }
        if (decisionsPath)
        {
            auto decision = readChainDecisions(decisionsPath, nodes);
            if (!decision)
            {
                context.addError("EXPERIMENT_CHAIN_DECISIONS", toString(decision.takeError()));
                return;
            }
            policyBudget = decision->exitBudget;
            // Only ordinary blocks can own feedback PHIs or exit expressions.
            exitExpressions.clear();
            context.ordinaryFeedbackValues.clear();
            for (unsigned i = 0; i < nodes.size(); ++i)
            {
                auto &n = nodes[i];
                if (!decision->ids.count(i))
                {
                    context.combinationalValues.erase(n.op);
                    continue;
                }
                context.combinationalValues.insert(n.op);
                if (n.feedback)
                    context.ordinaryFeedbackValues[n.op] = n.feedback;
                if (n.exit)
                    exitExpressions.emplace_back(n.op, std::move(n.roots));
            }
        }
    }
    // IR block order need not be dominance order. Recheck the entire exit
    // expression after selection, including the newly exposed live-out paths.
    for (const auto &entry : exitExpressions)
    {
        if (!context.combinationalValues.count(entry.first))
            continue;
        std::map<const Instruction *, double> cache;
        std::set<const Instruction *> visited;
        std::vector<const Instruction *> pending{entry.first};
        bool withinBudget = true;
        while (!pending.empty())
        {
            const Instruction *value = pending.back();
            pending.pop_back();
            if (!visited.insert(value).second)
                continue;
            // Exit expressions are admitted only for ordinary, non-pipelined loops.
            withinBudget &= backedgeExpressionDelay(context, *value, cache) <= policyBudget;
            if (context.combinationalValues.count(value))
                for (const User *user : value->users())
                    if (const auto *consumer = dyn_cast<Instruction>(user))
                        if (!isa<DbgInfoIntrinsic>(consumer) && !isa<PHINode>(consumer) &&
                            !consumer->isTerminator())
                            pending.push_back(consumer);
        }
        if (!withinBudget)
            context.combinationalValues.erase(entry.first);
        else
            context.ordinaryLiveOutExpressionRoots.insert(entry.second.begin(), entry.second.end());
    }
    // A later consumer may have inserted a timing cut at a candidate update.
    for (auto entry = context.ordinaryFeedbackValues.begin();
         entry != context.ordinaryFeedbackValues.end();)
        if (!context.combinationalValues.count(entry->first))
            entry = context.ordinaryFeedbackValues.erase(entry);
        else
            ++entry;
}

void selectCombinationalValues(HLSBackendContext &context, const LoopInfo &loops,
                               const ChainPolicy &policy)
{
    const char *graph = std::getenv("HI_EXPERIMENT_CHAIN_GRAPH");
    const char *decisions = std::getenv("HI_EXPERIMENT_CHAIN_DECISIONS");
    if (graph || decisions)
        selectChains<true>(context, loops, policy, graph, decisions);
    else
        selectChains<false>(context, loops, policy, nullptr, nullptr);
}

double backedgeExpressionDelay(const HLSBackendContext &context,
                               const Instruction &instruction,
                               std::map<const Instruction *, double> &cache)
{
    const auto cached = cache.find(&instruction);
    if (cached != cache.end())
        return cached->second;
    const bool wiring = (isa<CastInst>(instruction) &&
                         instruction.getOperand(0)->getType()->isIntegerTy()) ||
                        isa<FreezeInst>(instruction);
    if (!instruction.getType()->isIntegerTy() || instruction.mayReadOrWriteMemory() ||
        instruction.mayHaveSideEffects() ||
        !(wiring || isa<BinaryOperator>(instruction) || isa<ICmpInst>(instruction) ||
          isa<SelectInst>(instruction)))
        return INFINITY;
    const auto delay = context.delayModel.find(&instruction);
    const auto latency = context.latencyModel.find(&instruction);
    if (!wiring && (delay == context.delayModel.end() ||
        !std::isfinite(delay->second) || delay->second < 0 ||
        latency == context.latencyModel.end() || latency->second != 0))
        return INFINITY;
    double inputDelay = 0;
    for (const Use &operand : instruction.operands())
        if (const auto *producer = dyn_cast<Instruction>(operand.get()))
            if (context.combinationalValues.count(producer))
                inputDelay = std::max(inputDelay, backedgeExpressionDelay(context, *producer, cache));
    return cache[&instruction] = inputDelay + (wiring ? 0.0 : delay->second);
}

std::string uniqueName(const std::string &base, std::set<std::string> &used)
{
    std::string result = base;
    unsigned suffix = 0;
    while (!used.insert(result).second)
        result = base + "_" + std::to_string(++suffix);
    return result;
}

std::vector<const BasicBlock *> hardwareSuccessors(
    const BasicBlock *block,
    const std::map<const BasicBlock *, const BasicBlock *> &pipelineExits)
{
    const auto pipeline = pipelineExits.find(block);
    if (pipeline != pipelineExits.end())
        return {pipeline->second};
    return {succ_begin(block), succ_end(block)};
}

bool detectControlFlowCycle(
    const Function &function,
    const std::map<const BasicBlock *, const BlockSchedule *> &blockSchedules,
    const std::map<const BasicBlock *, const BasicBlock *> &pipelineExits)
{
    std::map<const BasicBlock *, unsigned> color;
    std::function<bool(const BasicBlock *)> visit = [&](const BasicBlock *block) {
        color[block] = 1;
        for (const BasicBlock *successor : hardwareSuccessors(block, pipelineExits))
        {
            if (!blockSchedules.count(successor))
                continue;
            if (color[successor] == 1)
                return true;
            if (color[successor] == 0 && visit(successor))
                return true;
        }
        color[block] = 2;
        return false;
    };
    return visit(&function.getEntryBlock());
}

long long getAcyclicLatency(
    const BasicBlock *block,
    const std::map<const BasicBlock *, const BlockSchedule *> &blockSchedules,
    const std::map<const BasicBlock *, const BasicBlock *> &pipelineExits,
    std::map<const BasicBlock *, long long> &memo)
{
    auto cached = memo.find(block);
    if (cached != memo.end())
        return cached->second;
    const BlockSchedule *schedule = blockSchedules.at(block);
    long long successorLatency = 0;
    for (const BasicBlock *successor : hardwareSuccessors(block, pipelineExits))
    {
        if (blockSchedules.count(successor))
        {
            successorLatency =
                std::max(successorLatency,
                         getAcyclicLatency(successor, blockSchedules,
                                           pipelineExits, memo));
        }
    }
    const long long blockLatency = schedule->executionLatency > 0
                                       ? schedule->executionLatency
                                       : schedule->stateCount;
    const long long latency = blockLatency + successorLatency;
    memo[block] = latency;
    return latency;
}

LoopPipelineInfo *findPipeline(HLSBackendContext &context,
                               const BasicBlock *block)
{
    for (LoopPipelineInfo &pipeline : context.pipelineRegions)
    {
        if (pipeline.header == block)
            return &pipeline;
    }
    return nullptr;
}

bool isTerminalPipelineExit(const HLSBackendContext &context,
                            const BasicBlock &block)
{
    const bool isPipelineExit = std::any_of(
        context.pipelineRegions.begin(), context.pipelineRegions.end(),
        [&](const LoopPipelineInfo &pipeline) {
            return pipeline.exit == &block;
        });
    if (!isPipelineExit || !isa<ReturnInst>(block.getTerminator()))
        return false;
    return std::all_of(block.begin(), block.end(),
                       [](const Instruction &instruction) {
                           return isa<PHINode>(instruction) ||
                                  isa<ReturnInst>(instruction) ||
                                  isIgnoredIntrinsic(instruction);
                       });
}

int positiveCeilingDivide(int numerator, unsigned denominator)
{
    if (numerator <= 0 || denominator == 0)
        return 1;
    return std::max(
        1, (numerator + static_cast<int>(denominator) - 1) /
               static_cast<int>(denominator));
}

const ScalarRecurrenceDependence *findScalarRecurrence(
    const LoopPipelineInfo &pipeline, const PHINode *phi)
{
    for (const ScalarRecurrenceDependence &dependence :
         pipeline.scalarRecurrences)
    {
        if (dependence.phi == phi)
            return &dependence;
    }
    return nullptr;
}

void discoverPipelineHardwareValues(const HLSBackendContext &context,
                                    BasicBlock &block,
                                    LoopPipelineInfo &pipeline,
                                    std::set<Instruction *> &liveOperations)
{
    pipeline.contextValues.clear();
    pipeline.derivedValues.clear();
    pipeline.liveOutValues.clear();
    std::vector<const Value *> worklist;

    for (Instruction &instruction : block)
    {
        if (context.constantValues.count(&instruction))
            continue;
        const auto event = context.memoryAccesses.find(&instruction);
        if (isBackendStore(&instruction) ||
            (event != context.memoryAccesses.end() && event->second.isFIFO))
            worklist.push_back(&instruction);

        if (!scalarBitWidth(instruction.getType()))
            continue;
        for (const User *user : instruction.users())
        {
            const auto *userInstruction = dyn_cast<Instruction>(user);
            if (!userInstruction || userInstruction->getParent() == &block ||
                isa<DbgInfoIntrinsic>(userInstruction))
            {
                continue;
            }
            if (isa<PHINode>(userInstruction) &&
                userInstruction->getParent() == pipeline.exit &&
                std::none_of(context.pipelineRegions.begin(), context.pipelineRegions.end(),
                    [&](const LoopPipelineInfo &successor) { return successor.header == pipeline.exit; }))
            {
                worklist.push_back(&instruction);
                continue;
            }
            if (isa<ReturnInst>(userInstruction) &&
                userInstruction->getParent() == pipeline.exit &&
                isTerminalPipelineExit(context, *pipeline.exit))
            {
                worklist.push_back(&instruction);
                continue;
            }
            pipeline.liveOutValues.insert(&instruction);
            worklist.push_back(&instruction);
        }
    }

    if (pipeline.exit)
    {
        for (const Instruction &instruction : *pipeline.exit)
        {
            const auto *phi = dyn_cast<PHINode>(&instruction);
            if (!phi)
                break;
            const Value *incoming = phi->getIncomingValueForBlock(&block);
            if (incoming)
                worklist.push_back(incoming);
        }
    }

    std::set<const Value *> visited;
    while (!worklist.empty())
    {
        const Value *value = worklist.back();
        worklist.pop_back();
        if (!value || !visited.insert(value).second)
            continue;

        const auto *instruction = dyn_cast<Instruction>(value);
        if (!instruction || instruction->getParent() != &block)
            continue;

        if (const auto *phi = dyn_cast<PHINode>(instruction))
        {
            const auto phiInfo = std::find_if(
                pipeline.phis.begin(), pipeline.phis.end(),
                [&](const PipelinePhiInfo &candidate) {
                    return candidate.phi == phi;
                });
            if (phiInfo != pipeline.phis.end() && phiInfo->affine)
            {
                pipeline.derivedValues.insert(phi);
                continue;
            }
            if (scalarBitWidth(phi->getType()))
                pipeline.contextValues.insert(phi);
            const ScalarRecurrenceDependence *dependence =
                findScalarRecurrence(pipeline, phi);
            if (dependence && dependence->exact && dependence->source)
                worklist.push_back(dependence->source);
            else if (phiInfo != pipeline.phis.end() &&
                     phiInfo->recurrenceValue)
                worklist.push_back(phiInfo->recurrenceValue);
            continue;
        }

        if (isIgnoredIntrinsic(*instruction) || instruction->isTerminator() ||
            context.constantValues.count(instruction))
            continue;
        liveOperations.insert(const_cast<Instruction *>(instruction));
        if (scalarBitWidth(instruction->getType()) &&
            !context.combinationalValues.count(instruction))
            pipeline.contextValues.insert(instruction);
        for (const Use &operandUse : instruction->operands())
            worklist.push_back(operandUse.get());
    }
}

bool schedulePipelineBlock(HLSBackendContext &context, BasicBlock &block,
                           LoopPipelineInfo &pipeline,
                           BlockSchedule &blockSchedule,
                           unsigned &valueIndex)
{
    std::vector<Instruction *> operations;
    std::set<Instruction *> liveOperations;
    std::map<std::pair<std::string, unsigned>, unsigned> accessCount;
    std::map<std::string, unsigned> requestsPerIteration;
    std::set<std::string> conservativeMemories;
    if (!pipeline.dependenceAnalysisValid)
    {
        context.addError(
            "BACKEND_DEPENDENCE_ANALYSIS_MISSING",
            "Pipeline scheduling requires backend dependence analysis.",
            pipeline.label);
        return false;
    }
    discoverPipelineHardwareValues(context, block, pipeline, liveOperations);
    for (Instruction &instruction : block)
    {
        if (!isDatapathInstruction(instruction) ||
            !liveOperations.count(&instruction))
            continue;
        operations.push_back(&instruction);
        const auto access = context.memoryAccesses.find(&instruction);
        if (access == context.memoryAccesses.end())
            continue;
        const MemoryObject *memory =
            findMemoryObject(context, access->second.memory);
        if (!memory)
            continue;
        if (memory->hasCombinationalScalarReads() && !access->second.isWrite)
            continue;
        ++requestsPerIteration[memory->name];
        if (access->second.iterationBanks.empty())
            conservativeMemories.insert(memory->name);
        for (unsigned bank : accessBanks(*memory, access->second))
            ++accessCount[{access->second.memory, bank}];
    }

    pipeline.memoryMII = 1;
    for (const auto &entry : accessCount)
    {
        const MemoryObject *memory =
            findMemoryObject(context, entry.first.first);
        const unsigned ports = memory ? memory->ports : 1;
        if (!conservativeMemories.count(entry.first.first))
        {
            const unsigned capacity = ports * memory->banks;
            pipeline.memoryMII = std::max(pipeline.memoryMII, static_cast<int>(
                (requestsPerIteration.at(memory->name) + capacity - 1) / capacity));
            continue;
        }
        const int lowerBound = static_cast<int>(
            (entry.second + ports - 1) / ports);
        pipeline.memoryMII = std::max(pipeline.memoryMII, lowerBound);
    }

    int candidateII = std::max(
        1, std::max(pipeline.requestedII, pipeline.memoryMII));
    // Each iterative FP instruction owns a non-pipelined functional unit.
    // It cannot accept another iteration until its fixed completion slot.
    pipeline.resourceMII = 1;
    for (Instruction *instruction : operations)
        if (isIterativeFloating(*instruction))
            pipeline.resourceMII = std::max(pipeline.resourceMII, getLatency(context, *instruction));
    candidateII = std::max(candidateII, pipeline.resourceMII);
    pipeline.forwardedLoads.clear();
    for (Instruction *instruction : operations)
    {
        // The pipeline lifetime analysis retains a dynamic bank address until
        // its response edge, including registered address expressions.
        if (canForwardMemoryResponse(context, *instruction, true))
            pipeline.forwardedLoads.insert(instruction);
    }
    std::map<const Instruction *, int> selectedStart;
    for (unsigned attempt = 0; attempt < 4096 + operations.size(); ++attempt)
    {
        std::map<const Instruction *, int> completionCycle;
        struct Reservation { const MemoryAccessInfo *access; int start; unsigned port; };
        std::vector<Reservation> reservations;
        std::map<const Instruction *, int> startCycles;
        int maximumCompletion = 0;
        bool retryPorts = false;

        for (Instruction *instruction : operations)
        {
            int startCycle = 0;
            for (const Use &operandUse : instruction->operands())
            {
                const auto *operandInstruction =
                    dyn_cast<Instruction>(operandUse.get());
                if (!operandInstruction || operandInstruction->getParent() != &block)
                    continue;
                const auto completion = completionCycle.find(operandInstruction);
                if (completion != completionCycle.end())
                    startCycle = std::max(startCycle, completion->second);
            }

            for (const MemoryDependenceInfo &dependence :
                 pipeline.memoryDependences)
            {
                if (!dependence.exists || dependence.distance != 0 ||
                    dependence.sink != instruction)
                {
                    continue;
                }
                const auto sourceStart = startCycles.find(dependence.source);
                if (sourceStart != startCycles.end())
                {
                    startCycle = std::max(
                        startCycle,
                        sourceStart->second + dependence.sourceEventOffset +
                            static_cast<int>(dependence.minimumSeparation) -
                            dependence.sinkEventOffset);
                }
            }

            const auto memoryAccess = context.memoryAccesses.find(instruction);
            if (memoryAccess != context.memoryAccesses.end())
            {
                const MemoryObject *memory = findMemoryObject(
                    context, memoryAccess->second.memory);
                const unsigned ports = memory ? memory->ports : 1;
                const bool scalarRead = memory && memory->hasCombinationalScalarReads() &&
                                        !memoryAccess->second.isWrite;
                bool assigned = scalarRead;
                const int searchEnd = startCycle + std::max(64, 2 * candidateII);
                for (; !assigned && startCycle < searchEnd; ++startCycle)
                {
                    for (unsigned port = 0; port < ports; ++port)
                    {
                        const bool conflict = std::any_of(reservations.begin(), reservations.end(),
                            [&](const Reservation &prior) {
                                return prior.port == port && memoryRequestsConflict(
                                    memoryAccess->second, startCycle, *prior.access, prior.start, candidateII);
                            });
                        if (!conflict)
                        {
                            reservations.push_back({&memoryAccess->second, startCycle, port});
                            assigned = true;
                            break;
                        }
                    }
                    if (assigned)
                        break;
                }
                if (!assigned)
                {
                    retryPorts = true;
                    break;
                }
            }

            const int latency = getLatency(context, *instruction);
            startCycles[instruction] = startCycle;
            completionCycle[instruction] = startCycle + latency;
            maximumCompletion =
                std::max(maximumCompletion, startCycle + latency);
        }

        if (retryPorts)
        {
            pipeline.memoryMII = ++candidateII;
            continue;
        }
        bool retryCapture = false;
        for (auto it = pipeline.forwardedLoads.begin();
             it != pipeline.forwardedLoads.end();)
        {
            std::set<int> samplingCycles;
            const int responseCycle = completionCycle.at(*it);
            if (!pipelineSamplingCycles(context, pipeline, *it, startCycles,
                                        samplingCycles) ||
                samplingCycles != std::set<int>{responseCycle})
            {
                it = pipeline.forwardedLoads.erase(it);
                retryCapture = true;
            }
            else
                ++it;
        }
        if (retryCapture)
            continue;

        int requiredII = candidateII;
        pipeline.recurrenceMII = 1;
        for (const ScalarRecurrenceDependence &dependence :
             pipeline.scalarRecurrences)
        {
            if (!dependence.exact || !dependence.source ||
                dependence.sinks.empty())
            {
                const auto completion =
                    completionCycle.find(dependence.source);
                if (completion != completionCycle.end())
                {
                    const int fallbackII = completion->second + 1;
                    pipeline.recurrenceMII =
                        std::max(pipeline.recurrenceMII, fallbackII);
                    requiredII = std::max(requiredII, fallbackII);
                }
                continue;
            }
            const auto completion = completionCycle.find(dependence.source);
            if (completion == completionCycle.end())
                continue;
            for (const Instruction *sink : dependence.sinks)
            {
                const auto start = startCycles.find(sink);
                if (start == startCycles.end())
                    continue;
                const int recurrenceII = positiveCeilingDivide(
                    completion->second - start->second,
                    dependence.distance);
                pipeline.recurrenceMII =
                    std::max(pipeline.recurrenceMII, recurrenceII);
                requiredII = std::max(requiredII, recurrenceII);
            }
        }

        pipeline.conservativeMemoryDependence = false;
        pipeline.memoryDependenceMII = 1;
        for (const MemoryDependenceInfo &dependence :
             pipeline.memoryDependences)
        {
            if (!dependence.exists)
                continue;
            if (!dependence.exact)
                pipeline.conservativeMemoryDependence = true;
            if (dependence.distance == 0)
                continue;
            const auto sourceStart = startCycles.find(dependence.source);
            const auto sinkStart = startCycles.find(dependence.sink);
            if (sourceStart == startCycles.end() ||
                sinkStart == startCycles.end())
            {
                pipeline.conservativeMemoryDependence = true;
                requiredII = std::max(requiredII, maximumCompletion + 1);
                continue;
            }
            const int dependenceII = positiveCeilingDivide(
                sourceStart->second + dependence.sourceEventOffset +
                    static_cast<int>(dependence.minimumSeparation) -
                    sinkStart->second - dependence.sinkEventOffset,
                dependence.distance);
            pipeline.memoryDependenceMII =
                std::max(pipeline.memoryDependenceMII, dependenceII);
            requiredII = std::max(requiredII, dependenceII);
        }

        if (requiredII > candidateII)
        {
            candidateII = requiredII;
            continue;
        }
        selectedStart = std::move(startCycles);
        break;
    }

    if (selectedStart.size() != operations.size())
    {
        context.addError(
            "BACKEND_PIPELINE_SCHEDULING_FAILED",
            "Modulo scheduling did not find a legal initiation interval.",
            pipeline.label);
        return false;
    }

    pipeline.achievedII = candidateII;
    for (const Instruction *load : pipeline.forwardedLoads)
        pipeline.contextValues.erase(load);
    const auto *terminalReturn = pipeline.exit ? dyn_cast<ReturnInst>(pipeline.exit->getTerminator()) : nullptr;
    const Value *returnValue = terminalReturn ? terminalReturn->getReturnValue() : nullptr;
    const auto *returnPhi = dyn_cast_or_null<PHINode>(returnValue);
    if (returnPhi && returnPhi->getParent() == pipeline.exit && returnPhi->hasOneUse())
        returnValue = returnPhi->getIncomingValueForBlock(pipeline.header);
    const auto *returnSource = dyn_cast_or_null<Instruction>(returnValue);
    pipeline.forwardedReturnValue = nullptr;
    if (returnSource && selectedStart.count(returnSource) &&
        (isa<BinaryOperator>(returnSource) || isa<ICmpInst>(returnSource) ||
         isa<SelectInst>(returnSource) || isa<CastInst>(returnSource)) &&
        getLatency(context, *returnSource) <= 1 &&
        std::all_of(pipeline.exit->begin(), pipeline.exit->end(), [](const Instruction &instruction) {
            return isa<PHINode>(instruction) || isa<DbgInfoIntrinsic>(instruction) || isa<ReturnInst>(instruction);
        }) &&
        std::all_of(returnSource->user_begin(), returnSource->user_end(), [&](const User *user) {
            if (user == terminalReturn || user == returnPhi || isa<DbgInfoIntrinsic>(user))
                return true;
            return std::any_of(pipeline.scalarRecurrences.begin(), pipeline.scalarRecurrences.end(),
                [&](const ScalarRecurrenceDependence &dependence) {
                    return dependence.exact && dependence.source == returnSource && dependence.phi == user;
                });
        }))
        pipeline.forwardedReturnValue = returnSource;
    // A zero-latency scalar-bank path can commit its last effect in stage zero.
    int retirementCycle = 0;
    for (Instruction *instruction : operations)
    {
        int writeCycle = selectedStart.at(instruction);
        if ((isBackendLoad(instruction) && !pipeline.forwardedLoads.count(instruction)) ||
            isIterativeFloating(*instruction))
            writeCycle += getLatency(context, *instruction) - 1;
        retirementCycle = std::max(retirementCycle, writeCycle);
        // A final side effect may coincide with done. An exported registered
        // value must instead be available before the retirement sampling edge.
        for (const User *user : instruction->users())
            if (const auto *consumer = dyn_cast<Instruction>(user);
                consumer && consumer->getParent() != &block && !isa<DbgInfoIntrinsic>(consumer))
                if (instruction != pipeline.forwardedReturnValue ||
                    (consumer != terminalReturn && consumer != returnPhi))
                    retirementCycle = std::max(retirementCycle,
                        selectedStart.at(instruction) + getLatency(context, *instruction));
    }
    if (pipeline.forwardedReturnValue && selectedStart.at(pipeline.forwardedReturnValue) != retirementCycle)
        pipeline.forwardedReturnValue = nullptr;
    pipeline.pipelineLatency = static_cast<unsigned>(retirementCycle);
    pipeline.stageCount = static_cast<unsigned>(
        (pipeline.pipelineLatency + candidateII - 1) / candidateII);
    pipeline.contextSlots = std::max(2U, pipeline.stageCount + 1);
    for (const ScalarRecurrenceDependence &dependence :
         pipeline.scalarRecurrences)
    {
        pipeline.contextSlots =
            std::max(pipeline.contextSlots, dependence.distance + 1);
    }
    pipeline.operationStartCycle = selectedStart;
    if (pipeline.resourceMII > pipeline.requestedII &&
        pipeline.resourceMII >= pipeline.memoryDependenceMII &&
        pipeline.resourceMII >= pipeline.memoryMII &&
        pipeline.resourceMII >= pipeline.recurrenceMII)
    {
        pipeline.limitingFactor = "iterative operator occupancy";
    }
    else if (pipeline.conservativeMemoryDependence &&
        pipeline.memoryDependenceMII > pipeline.requestedII &&
        pipeline.memoryDependenceMII >= pipeline.memoryMII &&
        pipeline.memoryDependenceMII >= pipeline.recurrenceMII)
    {
        pipeline.limitingFactor = "conservative mixed read/write memory dependence";
    }
    else if (pipeline.memoryDependenceMII > pipeline.requestedII &&
             pipeline.memoryDependenceMII >= pipeline.memoryMII &&
             pipeline.memoryDependenceMII >= pipeline.recurrenceMII)
    {
        pipeline.limitingFactor = "loop-carried memory dependence";
    }
    else if (pipeline.memoryMII > pipeline.requestedII &&
             pipeline.memoryMII >= pipeline.recurrenceMII)
    {
        pipeline.limitingFactor = "memory port capacity";
    }
    else if (pipeline.recurrenceMII > pipeline.requestedII)
    {
        pipeline.limitingFactor = "loop-carried recurrence";
    }
    else
    {
        pipeline.limitingFactor = "requested initiation interval";
    }

    if (pipeline.achievedII > pipeline.requestedII)
    {
        context.addWarning(
            "BACKEND_PIPELINE_II_RELAXED",
            "Requested II=" + std::to_string(pipeline.requestedII) +
                " cannot be achieved; the RTL backend uses II=" +
                std::to_string(pipeline.achievedII) + " because of " +
                pipeline.limitingFactor + ".",
            pipeline.label);
    }

    for (Instruction *instruction : operations)
    {
        InstructionSchedule schedule;
        schedule.instruction = instruction;
        const auto valueName = context.valueNames.find(instruction);
        schedule.name = valueName == context.valueNames.end()
                            ? "void_" + std::to_string(valueIndex++)
                            : valueName->second;
        schedule.opcode = instruction->getOpcodeName();
        schedule.block = blockSchedule.name;
        schedule.resultWidth = getResultWidth(*instruction);
        schedule.startCycle = selectedStart.at(instruction);
        schedule.latency = getLatency(context, *instruction);
        pipeline.operationStage[schedule.name] = static_cast<unsigned>(
            schedule.startCycle / pipeline.achievedII);
        pipeline.iterationOffset[schedule.name] =
            schedule.startCycle % pipeline.achievedII;
        blockSchedule.instructions.push_back(std::move(schedule));
    }

    blockSchedule.pipelined = true;
    blockSchedule.stateCount = 1;
    blockSchedule.executionLatency =
        2 + pipeline.pipelineLatency +
        static_cast<long long>(pipeline.tripCount - 1) * pipeline.achievedII;
    return true;
}

} // namespace

char HI_OperationScheduling::ID = 0;

HI_OperationScheduling::HI_OperationScheduling(HLSBackendContextPtr context)
    : ModulePass(ID), context(std::move(context))
{
}

bool HI_OperationScheduling::runOnModule(Module &module)
{
    if (!context || context->hasErrors() || !context->top)
        return false;

    context->module = &module;
    context->schedule = ScheduleResult();
    context->valueNames.clear();
    context->forwardedLoads.clear();
    context->ordinaryBackedgeBypasses.clear();
    context->ordinaryReadPhiBypasses.clear();
    context->ordinaryReturnExits.clear();
    context->ordinaryEntrySuccessor = nullptr;
    discoverHardwareConstants(*context);
    LoopInfo &loops = getAnalysis<LoopInfoWrapperPass>(*context->top).getLoopInfo();
    ChainPolicy chainPolicy;
    if (const char *text = std::getenv("HI_EXPERIMENT_CHAIN_POLICY"))
    {
        auto parsed = readChainPolicy(text);
        if (!parsed)
        {
            context->addError("EXPERIMENT_CHAIN_POLICY", toString(parsed.takeError()));
            return false;
        }
        chainPolicy = *parsed;
    }
    selectCombinationalValues(*context, loops, chainPolicy);
    if (context->hasErrors())
        return false;

    const char *graphPath = std::getenv("HI_EXPERIMENT_SCHEDULE_GRAPH");
    const char *schedulePath = std::getenv("HI_EXPERIMENT_SCHEDULE_REPLAY");
    const char *orderText = std::getenv("HI_EXPERIMENT_ORDER_WEIGHTS");
    const char *blocksText = std::getenv("HI_EXPERIMENT_ORDER_BLOCKS");
    std::set<std::string> selectedBlocks;
    if (blocksText)
    {
        auto parsed = json::parse(blocksText);
        if (!parsed)
        {
            context->addError("EXPERIMENT_ORDER_INPUT", toString(parsed.takeError()));
            return false;
        }
        if (!orderText || !parsed->getAsArray())
        {
            context->addError("EXPERIMENT_ORDER_INPUT", "a block list requires an order policy");
            return false;
        }
        for (const auto &item : *parsed->getAsArray())
        {
            if (!item.getAsString())
            {
                context->addError("EXPERIMENT_ORDER_INPUT", "expected block names");
                return false;
            }
            selectedBlocks.insert(item.getAsString()->str());
        }
    }
    OrderWeights weights{};
    if (orderText)
    {
        auto parsed = readOrderWeights(orderText);
        if (!parsed)
        {
            context->addError("EXPERIMENT_ORDER_INPUT", toString(parsed.takeError()));
            return false;
        }
        if (graphPath || schedulePath)
        {
            context->addError("EXPERIMENT_ORDER_INPUT", "order and exact-start modes require separate runs");
            return false;
        }
        weights = *parsed;
    }
    std::vector<int> proposedStarts;
    if (graphPath || schedulePath)
    {
        const Function &top = *context->top;
        if (top.size() != 1 || !isa<ReturnInst>(top.front().getTerminator()) ||
            !context->pipelineRegions.empty())
        {
            context->addError("EXPERIMENT_SCHEDULE_SCOPE", "expected a straight-line top function");
            return false;
        }
        for (const Instruction &instruction : top.front())
        {
            if (instruction.mayWriteToMemory() && !isIgnoredIntrinsic(instruction))
            {
                context->addError("EXPERIMENT_SCHEDULE_SCOPE", "expected read-only memory accesses");
                return false;
            }
            const auto access = context->memoryAccesses.find(&instruction);
            if (access != context->memoryAccesses.end() &&
                (access->second.isFIFO || !findMemoryObject(*context, access->second.memory)))
            {
                context->addError("EXPERIMENT_SCHEDULE_SCOPE", "expected a known non-FIFO memory");
                return false;
            }
        }
        auto starts = readExperimentalSchedule(schedulePath);
        if (!starts)
        {
            context->addError("EXPERIMENT_SCHEDULE_INPUT", toString(starts.takeError()));
            return false;
        }
        proposedStarts = std::move(*starts);
        if (schedulePath && proposedStarts.size() != static_cast<size_t>(
            std::count_if(top.front().begin(), top.front().end(), [&](const Instruction &instruction) {
                return isDatapathInstruction(instruction) && !context->constantValues.count(&instruction);
            })))
        {
            context->addError("EXPERIMENT_SCHEDULE_INPUT", "expected one start cycle per scheduled operation");
            return false;
        }
    }

    for (const BasicBlock &block : *context->top)
    {
        const auto *ret = dyn_cast<ReturnInst>(block.getTerminator());
        if (&block == &context->top->getEntryBlock() || !ret || pred_empty(&block) ||
            !std::all_of(block.begin(), block.end(), [&](const Instruction &instruction) {
                return &instruction == ret || isIgnoredIntrinsic(instruction) ||
                    context->constantValues.count(&instruction) ||
                    context->combinationalValues.count(&instruction);
            }))
            continue;
        const auto *returnValue = dyn_cast_or_null<Instruction>(ret->getReturnValue());
        std::map<const Instruction *, double> delays;
        if (returnValue && context->combinationalValues.count(returnValue) &&
            backedgeExpressionDelay(*context, *returnValue, delays) >
                context->configuration.clockPeriodNs * 0.7)
            continue;
        const bool ordinaryPredecessors = std::all_of(pred_begin(&block), pred_end(&block),
            [&](const BasicBlock *predecessor) {
                return isa<BranchInst>(predecessor->getTerminator()) &&
                    std::none_of(context->pipelineRegions.begin(), context->pipelineRegions.end(),
                        [&](const LoopPipelineInfo &pipeline) {
                            return pipeline.header == predecessor ||
                                std::find(pipeline.blocks.begin(), pipeline.blocks.end(), predecessor) != pipeline.blocks.end();
                        });
            });
        if (ordinaryPredecessors)
            context->ordinaryReturnExits.insert(&block);
    }

    Function &top = *context->top;
    ScalarEvolution &scalarEvolution =
        getAnalysis<ScalarEvolutionWrapperPass>(top).getSE();
    std::set<std::string> usedValueNames;
    unsigned argumentIndex = 0;
    for (Argument &argument : top.args())
    {
        if (!scalarBitWidth(argument.getType()))
        {
            ++argumentIndex;
            continue;
        }
        const std::string sourceName = argument.hasName()
                                           ? argument.getName().str()
                                           : "arg" + std::to_string(argumentIndex);
        context->valueNames[&argument] = uniqueName(
            "arg_" + sanitizeVerilogIdentifier(sourceName,
                                                 "arg" + std::to_string(argumentIndex)),
            usedValueNames);
        ++argumentIndex;
    }

    unsigned valueIndex = 0;
    for (BasicBlock &block : top)
    {
        for (Instruction &instruction : block)
        {
            if (!scalarBitWidth(instruction.getType()))
                continue;
            const std::string sourceName = instruction.hasName()
                                               ? instruction.getName().str()
                                               : "v" + std::to_string(valueIndex);
            context->valueNames[&instruction] = uniqueName(
                "v_" + sanitizeVerilogIdentifier(sourceName,
                                                   "v" + std::to_string(valueIndex)),
                usedValueNames);
            ++valueIndex;
        }
    }

    std::set<std::string> usedBlockNames;
    unsigned nextState = 1;
    unsigned blockIndex = 0;
    for (BasicBlock &block : top)
    {
        BlockSchedule blockSchedule;
        blockSchedule.block = &block;
        const std::string sourceName =
            block.hasName() ? block.getName().str()
                            : "block" + std::to_string(blockIndex);
        blockSchedule.name = uniqueName(
            sanitizeVerilogIdentifier(sourceName,
                                      "block" + std::to_string(blockIndex)),
            usedBlockNames);

        if (LoopPipelineInfo *pipeline = findPipeline(*context, &block))
        {
            if (!schedulePipelineBlock(*context, block, *pipeline,
                                       blockSchedule, valueIndex))
            {
                return false;
            }
            blockSchedule.firstState = nextState;
            nextState += blockSchedule.stateCount;
            context->schedule.blocks.push_back(std::move(blockSchedule));
            ++blockIndex;
            continue;
        }

        for (Instruction &instruction : block)
            if (canForwardMemoryResponse(*context, instruction))
                context->forwardedLoads.insert(&instruction);
        const unsigned initialValueIndex = valueIndex;
        const unsigned initialOrderingCycles = context->schedule.memoryOrderingCycles;
        const unsigned initialPortConflicts = context->schedule.memoryPortConflicts;
        const unsigned initialPortCycles = context->schedule.memoryPortSerializationCycles;
        while (true)
        {
            valueIndex = initialValueIndex;
            context->schedule.memoryOrderingCycles = initialOrderingCycles;
            context->schedule.memoryPortConflicts = initialPortConflicts;
            context->schedule.memoryPortSerializationCycles = initialPortCycles;
            blockSchedule.instructions.clear();
            std::map<const Instruction *, int> completionCycle;
            std::vector<std::pair<const MemoryAccessInfo *, int>> memoryRequests;
            std::map<std::string, std::map<unsigned, std::map<int, unsigned>>> memoryPortUsage;
            int maximumCompletion = 0;
            const bool useOrder = orderText && (!blocksText || selectedBlocks.count(blockSchedule.name));
            for (Instruction *operation : allocationOrder(block, *context, useOrder ? &weights : nullptr))
            {
                Instruction &instruction = *operation;
                const int proposedStart = schedulePath ? proposedStarts[blockSchedule.instructions.size()] : 0;
                int startCycle = 0;
                for (const Use &operandUse : instruction.operands())
                {
                    const auto *operandInstruction = dyn_cast<Instruction>(operandUse.get());
                    if (!operandInstruction || operandInstruction->getParent() != &block)
                        continue;
                    auto completion = completionCycle.find(operandInstruction);
                    if (completion != completionCycle.end())
                        startCycle = std::max(startCycle, completion->second);
                }

                auto memoryAccess = context->memoryAccesses.find(&instruction);
                if (memoryAccess != context->memoryAccesses.end())
                {
                    const MemoryObject *memory =
                        findMemoryObject(*context, memoryAccess->second.memory);
                    const unsigned ports = memory ? memory->ports : 1;
                    const std::vector<unsigned> banks =
                        memory ? accessBanks(*memory, memoryAccess->second)
                               : std::vector<unsigned>{0};
                    const int dataReadyCycle = startCycle;
                    for (const auto &previous : memoryRequests)
                    {
                        const MemoryAccessInfo &source = *previous.first;
                        const MemoryAccessInfo &sink = memoryAccess->second;
                        if (source.memory != sink.memory)
                            continue;
                        if (sink.isFIFO)
                        {
                            // FIFO reads consume tokens: RAR must be ordered too.
                            startCycle = std::max(startCycle, previous.second + 1);
                            continue;
                        }
                        if (!source.isWrite && !sink.isWrite)
                            continue;
                        if (source.bankMappingExact && sink.bankMappingExact &&
                            std::none_of(source.possibleBanks.begin(), source.possibleBanks.end(),
                                         [&](unsigned bank)
                                         {
                                             return std::find(sink.possibleBanks.begin(),
                                                              sink.possibleBanks.end(),
                                                              bank) != sink.possibleBanks.end();
                                         }))
                            continue;
                        const SCEV *difference = scalarEvolution.getMinusSCEV(
                            scalarEvolution.getSCEV(const_cast<Value *>(source.pointerOperand)),
                            scalarEvolution.getSCEV(const_cast<Value *>(sink.pointerOperand)));
                        const auto *constant = dyn_cast<SCEVConstant>(difference);
                        if (constant && !constant->getAPInt().isZero())
                            continue;
                        // Scalar inputs can be sampled on the same edge that
                        // commits a following write. RAW/WAW still need a later
                        // edge; synchronous RAM requests retain their ordering.
                        const int separation = memory && memory->hasCombinationalScalarReads() &&
                            !source.isWrite && sink.isWrite ? 0 : 1;
                        startCycle = std::max(startCycle, previous.second + separation);
                    }
                    context->schedule.memoryOrderingCycles += startCycle - dataReadyCycle;
                    startCycle = std::max(startCycle, proposedStart);
                    const int requestedCycle = startCycle;
                    memoryRequests.emplace_back(&memoryAccess->second, startCycle);
                    auto conflicts = [&](int cycle)
                    {
                        if (memory && memory->hasCombinationalScalarReads() &&
                            !memoryAccess->second.isWrite)
                            return false;
                        return std::any_of(
                            banks.begin(), banks.end(),
                            [&](unsigned bank) {
                                return memoryPortUsage[memoryAccess->second.memory][bank][cycle] >=
                                       ports;
                            });
                    };
                    while (conflicts(startCycle))
                    {
                        ++startCycle;
                    }
                    memoryRequests.back().second = startCycle;
                    if (startCycle != requestedCycle)
                    {
                        ++context->schedule.memoryPortConflicts;
                        context->schedule.memoryPortSerializationCycles +=
                            static_cast<unsigned>(startCycle - requestedCycle);
                    }
                    if (!memory || !memory->hasCombinationalScalarReads() ||
                        memoryAccess->second.isWrite)
                        for (unsigned bank : banks)
                            ++memoryPortUsage[memoryAccess->second.memory][bank][startCycle];
                }
                else
                    startCycle = std::max(startCycle, proposedStart);

                const int latency = getLatency(*context, instruction);
                completionCycle[&instruction] = startCycle + latency;
                maximumCompletion = std::max(maximumCompletion, startCycle + latency);

                InstructionSchedule schedule;
                schedule.instruction = &instruction;
                auto valueName = context->valueNames.find(&instruction);
                schedule.name = valueName == context->valueNames.end()
                                    ? "void_" + std::to_string(valueIndex++)
                                    : valueName->second;
                schedule.opcode = instruction.getOpcodeName();
                schedule.block = blockSchedule.name;
                schedule.resultWidth = getResultWidth(instruction);
                schedule.startCycle = startCycle;
                schedule.latency = latency;
                blockSchedule.instructions.push_back(std::move(schedule));
            }

            LoopPipelineInfo localRegion;
            localRegion.header = &block;
            std::map<const Instruction *, int> startCycles;
            for (const InstructionSchedule &schedule : blockSchedule.instructions)
                startCycles[schedule.instruction] = schedule.startCycle;
            bool retryCapture = false;
            for (auto it = context->forwardedLoads.begin(); it != context->forwardedLoads.end();)
            {
                if ((*it)->getParent() != &block)
                {
                    ++it;
                    continue;
                }
                std::set<int> cycles;
                if (!pipelineSamplingCycles(*context, localRegion, *it, startCycles, cycles) ||
                    cycles != std::set<int>{completionCycle.at(*it)})
                {
                    it = context->forwardedLoads.erase(it);
                    retryCapture = true;
                }
                else
                    ++it;
            }
            if (retryCapture)
                continue;

            const bool terminalPipelineExit = isTerminalPipelineExit(*context, block);
            int controlCycle = std::max(0, maximumCompletion - 1);
            std::function<void(const Value *)> requireReady = [&](const Value *value)
            {
                const auto *instruction = dyn_cast<Instruction>(value);
                const auto ready = completionCycle.find(instruction);
                if (ready != completionCycle.end())
                    controlCycle = std::max(controlCycle, ready->second);
                else if (instruction && context->combinationalValues.count(instruction))
                    for (const Use &operand : instruction->operands())
                        requireReady(operand.get());
            };
            for (const Use &operand : block.getTerminator()->operands())
                requireReady(operand.get());
            std::map<const PHINode *, const Instruction *> bypassCandidates;
            std::map<const Instruction *, double> bypassDelays;
            const Loop *loop = loops.getLoopFor(&block);
            const auto *selfBranch = dyn_cast<BranchInst>(block.getTerminator());
            if (loop && loop->getHeader() == &block && loop->getNumBlocks() == 1 &&
                std::none_of(context->pipelineRegions.begin(), context->pipelineRegions.end(),
                    [&](const LoopPipelineInfo &pipeline) {
                        return pipeline.header == &block ||
                            std::find(pipeline.blocks.begin(), pipeline.blocks.end(), &block) !=
                                pipeline.blocks.end();
                    }) &&
                selfBranch && selfBranch->isConditional() &&
                ((selfBranch->getSuccessor(0) == &block) !=
                 (selfBranch->getSuccessor(1) == &block)))
                for (const PHINode &phi : block.phis())
                {
                    if (phi.getNumIncomingValues() != 2 || phi.getBasicBlockIndex(&block) < 0)
                        continue;
                    const auto *update = dyn_cast<Instruction>(phi.getIncomingValueForBlock(&block));
                    if (update && update->getParent() == &block &&
                        !context->combinationalValues.count(update) &&
                        !context->constantValues.count(update) &&
                        completionCycle.count(update) && getLatency(*context, *update) == 1 &&
                        backedgeExpressionDelay(*context, *update, bypassDelays) <=
                            context->configuration.clockPeriodNs * 0.7)
                        bypassCandidates[&phi] = update;
                }
            std::vector<OrdinaryReadPhiBypass> readPhiCandidates;
            const bool ordinaryBlock = std::none_of(context->pipelineRegions.begin(),
                context->pipelineRegions.end(), [&](const LoopPipelineInfo &pipeline) {
                    return pipeline.header == &block ||
                        std::find(pipeline.blocks.begin(), pipeline.blocks.end(), &block) !=
                            pipeline.blocks.end();
                });
            for (const BasicBlock *successor : successors(&block))
            {
                if (context->ordinaryReturnExits.count(successor))
                    if (const Value *value = cast<ReturnInst>(successor->getTerminator())->getReturnValue())
                        requireReady(value);
                if (findPipeline(*context, successor))
                    continue;
                for (const PHINode &phi : successor->phis())
                    if (const Value *incoming = phi.getIncomingValueForBlock(&block))
                    {
                        const auto *load = dyn_cast<LoadInst>(incoming);
                        const auto access = context->memoryAccesses.find(load);
                        const MemoryObject *memory = access == context->memoryAccesses.end() ?
                            nullptr : findMemoryObject(*context, access->second.memory);
                        // The existing response capture is unchanged. Only the
                        // edge-local PHI samples Q directly on that same edge.
                        const bool ordinarySuccessor = std::none_of(context->pipelineRegions.begin(),
                            context->pipelineRegions.end(), [&](const LoopPipelineInfo &pipeline) {
                                return pipeline.header == successor ||
                                    std::find(pipeline.blocks.begin(), pipeline.blocks.end(), successor) !=
                                        pipeline.blocks.end();
                            });
                        if (ordinaryBlock && ordinarySuccessor && load && load->getParent() == &block &&
                            !context->forwardedLoads.count(load) && completionCycle.count(load) &&
                            memory && (memory->readLatency >= 1 || memory->fifoReadOnRequest) &&
                            (memory->banks == 1 || access->second.possibleBanks.size() == 1))
                        {
                            controlCycle = std::max(controlCycle, completionCycle.at(load) - 1);
                            if (std::none_of(readPhiCandidates.begin(), readPhiCandidates.end(),
                                    [&](const OrdinaryReadPhiBypass &item) { return item.phi == &phi; }))
                                readPhiCandidates.push_back({&block, &phi, load});
                            continue;
                        }
                        const auto bypass = bypassCandidates.find(&phi);
                        if (bypass != bypassCandidates.end())
                            controlCycle = std::max(controlCycle,
                                completionCycle.at(bypass->second) - 1);
                        else
                            requireReady(incoming);
                    }
            }
            // A shared operator drives the right expression only on its issue
            // edge. Later transitions must use the retained result register.
            for (const auto &bypass : bypassCandidates)
                if (controlCycle == completionCycle.at(bypass.second) - 1)
                    context->ordinaryBackedgeBypasses.insert(bypass);
            for (const OrdinaryReadPhiBypass &bypass : readPhiCandidates)
                if (controlCycle == completionCycle.at(bypass.load) - 1)
                    context->ordinaryReadPhiBypasses.push_back(bypass);
            // Side effects and the control transition may share an edge. Values
            // sampled by the branch, return, or successor PHI must already be ready.
            blockSchedule.stateCount = (terminalPipelineExit || context->ordinaryReturnExits.count(&block)) ?
                0 : controlCycle + 1;
            const auto *branch = dyn_cast<BranchInst>(block.getTerminator());
            if (&block == &top.getEntryBlock() && branch && branch->isUnconditional() &&
                !findPipeline(*context, branch->getSuccessor(0)) &&
                !context->ordinaryReturnExits.count(branch->getSuccessor(0)) &&
                std::all_of(block.begin(), block.end(), [&](const Instruction &instruction) {
                    return &instruction == branch || isa<AllocaInst>(instruction) ||
                           isIgnoredIntrinsic(instruction) || context->constantValues.count(&instruction) ||
                           ordinaryEntryValueDelay(*context, &instruction) <=
                               context->configuration.clockPeriodNs * 0.7;
                }))
            {
                const BasicBlock *successor = branch->getSuccessor(0);
                const bool initialPhisReady = std::all_of(successor->phis().begin(), successor->phis().end(),
                    [&](const PHINode &phi) {
                        const Value *initial = phi.getIncomingValueForBlock(&block);
                        return initial && ordinaryEntryValueDelay(*context, initial) <=
                            context->configuration.clockPeriodNs * 0.7;
                    });
                if (initialPhisReady)
                {
                    // Initial PHIs use a separate live-port expression on the
                    // accepted-start edge, not the argument registers being set.
                    context->ordinaryEntrySuccessor = successor;
                    blockSchedule.stateCount = 0;
                    for (InstructionSchedule &operation : blockSchedule.instructions)
                        if (operation.instruction->getType()->isIntegerTy())
                        {
                            context->combinationalValues.insert(operation.instruction);
                            operation.startCycle = 0;
                            operation.latency = 0;
                        }
                }
            }
            if (&block == &top.getEntryBlock() && branch && branch->isUnconditional() &&
                findPipeline(*context, branch->getSuccessor(0)) && block.phis().empty() &&
                std::all_of(blockSchedule.instructions.begin(), blockSchedule.instructions.end(),
                    [](const InstructionSchedule &operation) {
                        return operation.resultWidth == 0 && operation.instruction &&
                               !operation.instruction->mayReadOrWriteMemory() &&
                               !operation.instruction->mayHaveSideEffects();
                    }))
                blockSchedule.stateCount = 0;
            blockSchedule.executionLatency = blockSchedule.stateCount;
            break;
        }
        if (schedulePath)
            for (size_t index = 0; index < proposedStarts.size(); ++index)
                if (blockSchedule.instructions[index].startCycle != proposedStarts[index])
                {
                    context->addError("EXPERIMENT_SCHEDULE_CONSTRAINT",
                                      "Light-HLS cannot honor start cycle for operation " + std::to_string(index));
                    return false;
                }
        if (graphPath)
        {
            std::string error = exportExperimentalGraph(graphPath, *context, blockSchedule);
            if (!error.empty())
            {
                context->addError("EXPERIMENT_SCHEDULE_OUTPUT", error);
                return false;
            }
        }
        blockSchedule.firstState = nextState;
        nextState += blockSchedule.stateCount;
        context->schedule.blocks.push_back(std::move(blockSchedule));
        ++blockIndex;
    }

    std::map<const BasicBlock *, const BlockSchedule *> blockSchedules;
    for (BlockSchedule &block : context->schedule.blocks)
    {
        blockSchedules[block.block] = &block;
        for (InstructionSchedule &instruction : block.instructions)
            context->schedule.instructionMap[instruction.instruction] = &instruction;
    }

    for (LoopPipelineInfo &pipeline : context->pipelineRegions)
    {
        pipeline.initializedAtEntry = false;
        BlockSchedule *entry = &context->schedule.blocks.front();
        const auto *branch = dyn_cast<BranchInst>(entry->block->getTerminator());
        if (entry->stateCount != 0 || pipeline.preheader != entry->block ||
            !branch || !branch->isUnconditional() ||
            branch->getSuccessor(0) != pipeline.header)
            continue;
        for (BlockSchedule &scheduled : context->schedule.blocks)
            if (scheduled.block == pipeline.header)
            {
                entry->firstState = scheduled.firstState;
                pipeline.initializedAtEntry = std::all_of(pipeline.phis.begin(), pipeline.phis.end(),
                    [&](const PipelinePhiInfo &phi) {
                        return !pipeline.contextValues.count(phi.phi) ||
                               isa<ConstantInt>(phi.initialValue) ||
                               isa<Argument>(phi.initialValue) ||
                               context->constantValues.count(phi.initialValue);
                    });
                if (pipeline.initializedAtEntry)
                    --scheduled.executionLatency;
            }
    }
    if (context->ordinaryEntrySuccessor)
        context->schedule.blocks.front().firstState =
            blockSchedules.at(context->ordinaryEntrySuccessor)->firstState;
    context->schedule.stateCount = nextState;
    context->schedule.pipelines = context->pipelineRegions;
    std::map<const BasicBlock *, const BasicBlock *> pipelineExits;
    for (const LoopPipelineInfo &pipeline : context->pipelineRegions)
        pipelineExits[pipeline.header] = pipeline.exit;
    context->schedule.hasControlFlowCycle =
        detectControlFlowCycle(top, blockSchedules, pipelineExits);
    if (context->schedule.hasControlFlowCycle)
    {
        context->schedule.latencyCycles = -1;
        context->addWarning(
            "BACKEND_DYNAMIC_LATENCY",
            "The top function contains a control-flow cycle. The schedule is valid, "
            "but a single static latency cannot be reported without loop-trip analysis.");
    }
    else
    {
        std::map<const BasicBlock *, long long> latencyMemo;
        context->schedule.latencyCycles = getAcyclicLatency(
            &top.getEntryBlock(), blockSchedules, pipelineExits,
            latencyMemo);
    }
    context->schedule.achievedII = 0;
    for (const LoopPipelineInfo &pipeline : context->pipelineRegions)
        context->schedule.achievedII =
            std::max(context->schedule.achievedII, pipeline.achievedII);
    context->schedule.valid = true;
    return false;
}

void HI_OperationScheduling::getAnalysisUsage(AnalysisUsage &usage) const
{
    usage.addRequired<LoopInfoWrapperPass>();
    usage.addRequired<ScalarEvolutionWrapperPass>();
    usage.setPreservesAll();
}
