# ThesisTrace Domain Glossary

## Identity and Access

**Operator**:
The Researcher entrusted with managing Researcher access and the shared Canonical Data used for research.
_避免混用_: Research Ownership, ordinary Researcher access

**Operator Capability**:
The indivisible authority assigned to one active Researcher to act as the Operator.
_避免混用_: Research Ownership, a second administrator identity

**Operator Proof**:
The Researcher's fresh confirmation authorizing one exact Operator action within one Login Session.
_避免混用_: Login Session, permission for a different action

**Researcher**:
An authenticated human who owns one private set of Research Folders,
ResearchRuns, Research Batches, and DailyTracks and may also hold the Operator
Capability without changing that Research Ownership.
_避免混用_: User, account, tenant, Personal Workspace

**Login Session**:
A revocable, time-bounded grant allowing one person to act as an active Researcher.
_避免混用_: Agent Chat Session, Research Session, ResearchRun

**Research Ownership**:
The invariant that binds every private Research resource to exactly one
Researcher and excludes every other Researcher.
_避免混用_: Login Session, Folder membership, optional owner

**Researcher Deactivation**:
The reversible Operator action that revokes a Researcher's access without
cancelling accepted Research or stopping DailyTracks, while preserving their
Research Ownership and private Research resources.
_避免混用_: Researcher deletion, ResearchRun cancellation, DailyTrack Stop,
expired Login Session

## 个人研究工作区

**个人研究工作区（Personal Research Workspace）**是研究者组织项目和开展对话的地方。每位研究者有一个工作区，换设备后仍可回到自己的项目和对话。

**聊天项目（Chat Project）**是研究者为组织相关对话建立的分组。在项目中可以找到这些对话里创建或明确引用的研究记录。

**研究对话（Research Conversation）**是研究者与研究助手之间可以接着进行的一段交流。同一段对话可以引用多次实验及其报告。

**发起对话（Originating Conversation）**是提交某次独立实验或某个研究批次的那段研究对话。完成通知回到这里，同一份报告也可以被其他对话引用。

**重新运行（Rerun）**是研究者沿用原研究方案和运行参数再次发起的一次新实验。默认使用提交时当前已发布的数据快照，原实验保留自己的报告和数据版本。

## Research and Alpha

**Investment Hypothesis**:
An optional human-readable claim about a market relationship that motivates an
Alpha.
_避免混用_: Alpha, formula, Strategy

**Alpha Proposal**:
A non-authoritative structured Research Agent presentation of one prospective
Alpha Formula and its research configuration inside an Agent Chat Session.
_避免混用_: Alpha, Browser Draft, ResearchRun, Result Bundle

**Alpha**:
An executable scoring rule that produces one cross-sectional score per eligible
instrument and Research Session.
_避免混用_: Investment Hypothesis, Alpha Values, Strategy

**Alpha Direction**:
The convention that a higher Alpha Value always expresses a stronger
expectation of higher future return.
_避免混用_: Automatic reversal, absolute IC, inferred direction

**Alpha Language**:
The notation available to researchers for expressing Alpha Formulae using approved fields and mathematical operations.
_避免混用_: Alpha Formula, investment narrative

**Alpha Formula**:
The author-written scoring expression in the Alpha Language, whose accepted meaning is fixed for a ResearchRun.
_避免混用_: Investment Hypothesis, Alpha Values, Strategy

**Composite Alpha**:
One Alpha Formula that explicitly combines multiple numeric inputs into one
Alpha Value per instrument and Research Session.
_避免混用_: Factor list, automatic weighting, model training

**Alpha Operator Set**:
The available arithmetic, time-series, rolling, and cross-sectional operations in the Alpha Language.
_避免混用_: Strategy rules, financial data fields

**Cross-Sectional Rank**:
The `rank(x)` Alpha operation that maps finite values to their relative position
among members of the selected Liquidity Universe that pass Research Eligibility for each Research Session.
_避免混用_: Time-series rank, whole-market rank, Industry Neutralization

**Alpha Authoring Catalog**:
The supported research fields and mathematical operations available when writing an Alpha Formula.
_避免混用_: All reported financial facts, a submitted Alpha

**Research Authoring Reference**:
The current, queryable contract for research workflows, Alpha syntax, Python SDK
members and executable examples, shared by the Console and Research Agent.
It describes supported authoring; the Alpha Authoring Catalog and Data Overview
determine current data availability, and admission independently validates each submission.
_避免混用_: Model training knowledge, data readiness, accepted ResearchRun

**Alpha Identifier**:
The unambiguous authoring name for a field or mathematical operation in an Alpha Formula.
_避免混用_: Display label, source statement column

**Effective Alpha Lookback**:
The farthest preceding Research Session required to evaluate an Alpha
Formula after nested lag and rolling operations are combined.
_避免混用_: Largest individual Window, last valid observations

**Alpha Diagnostic**:
A finding identifying a problem in an Alpha Formula and the part of the formula responsible.
_避免混用_: A poor investment result, missing source data

**Missing Alpha Value**:
The absence of a usable Alpha score because required input or calculation is
missing, invalid, or non-finite.
_避免混用_: Zero, imputed value, partial-window result

**Alpha Values**:
The instrument-by-session scores produced by an Alpha Formula for the eligible research population.
_避免混用_: Alpha Formula, Target Portfolio, realized returns

## Research Lifecycle and Factor Evaluation

**Research Agent**:
An assistant that performs authorized Research and Daily Tracking actions on behalf of a Researcher, without owning the resulting research.
_避免混用_: Researcher, Operator, autonomous trader

**Research Agent Authority**:
The set of research actions a Researcher permits an assistant to perform on their behalf. Permission to create or inspect research does not imply permission to cancel research or stop tracking.
_避免混用_: Research Ownership, confirmation of a particular action

**Agent Chat Session**:
A Researcher-owned conversation that may propose or refer to multiple ResearchRuns while remaining independent of their lifecycles and results.
_避免混用_: Login Session, Research Session, ResearchRun

**Agent Chat Memory**:
The still-relevant facts, constraints, and decisions retained within one Agent Chat Session.
_避免混用_: Cross-conversation recall, current execution status, authoritative Research results

**Agent Chat Summary**:
The account of the current task's goal, progress, blockers, and next steps used to continue work within one Agent Chat Session.
_避免混用_: Agent Chat Memory, Result Bundle, completed research without authoritative evidence

**Research Folder**:
A one-level Researcher-owned grouping of ResearchRuns that organizes research without changing its accepted inputs or results.
Creation and renaming require a name unique within that Researcher's Folders,
after trimming surrounding whitespace and ignoring letter case. Folder IDs,
rather than names, identify ownership and Browser Drafts.
_避免混用_: Research Batch, Alpha definition

**Batch Research Folder**:
The per-Researcher system-created Research Folder for ResearchRuns admitted
through a Research Batch; Folder membership does not define Batch ownership.
_避免混用_: Research Batch, immutable membership, a folder with the same name

**Browser Draft**:
An unsubmitted, editable research proposal belonging to one Researcher and one Research Folder.
_避免混用_: Accepted ResearchRun, Alpha Proposal

**Research Kind**:
The choice of Factor Evaluation or Strategy Backtest fixed for one ResearchRun.
_避免混用_: Research Batch Kind, execution progress

**ResearchRun**:
One accepted research question with fixed inputs appropriate to its Research Kind,
Research Period, and Data Generation, followed through completion, failure, or cancellation.
_避免混用_: Research Folder, Browser Draft, Result Bundle

**Research Batch**:
An ordered group of ResearchRuns sharing one Research Period, Liquidity Universe, and Data Generation, admitted together and managed as one research request. Each item remains a separate ResearchRun with its own accepted inputs, applicable Industry Neutralization choice, and Result.
_避免混用_: Research Folder, one combined Result Bundle, Batch-Incremental Equivalence

**Research Batch Kind**:
The immutable choice between a group of Factor Evaluations and a group of
Strategy Backtests, including independent Strategies and configurations sharing one Alpha.
_避免混用_: Research Kind, mixed Research Kinds, inferred Batch type

**Research Batch Item**:
The association between one submitted batch item and its ResearchRun and execution outcome, preserved even when the completed ResearchRun is deleted.
_避免混用_: Result Bundle, mutable Folder membership

**Research Batch Cancellation**:
The explicit stop of a Research Batch’s unfinished work while preserving completed items and their Results.
_避免混用_: Research Deletion, Result rollback, individual Run cancellation

**Research Batch Progress**:
The completed portion of a Research Batch and the estimated work within its current incomplete item.
_避免混用_: Published Result, guaranteed completion time

**ResearchRun Progress**:
The completed Research Sessions within a ResearchRun, excluding work whose outcome is still unfinished.
_避免混用_: Partial Result, guaranteed completion time

**Research Execution Time**:
The cumulative measured wall time processing one ResearchRun's own data and
calculation slices. Queueing, work on other Batch Items, shared Batch preparation,
and pauses between slices do not contribute. Lifecycle timestamps are separate
facts; their difference is not Research Execution Time. Missing historical
measurements remain unknown.
_避免混用_: Run elapsed time, Batch elapsed time, CPU time

**Research Execution Opportunity**:
One allocation of execution capacity to a Researcher for an ordinary ResearchRun
or a complete Research Batch, granted independently within each research pool.
It counts when work is claimed, even if execution subsequently fails; a retry
requires another opportunity.
_避免混用_: Research admission, completed Result, Batch Item, Agent Chat Session

**Research Name**:
The mutable, non-unique display name of one ResearchRun.
_避免混用_: Alpha name, ResearchRun identity, immutable input

**Research Deletion**:
The explicit permanent removal of one terminal ResearchRun without deleting a
DailyTrack that originated from it.
_避免混用_: Cancel, Folder deletion, cascading Track deletion

**Result Bundle**:
The fixed, authoritative result of one successful ResearchRun, containing the findings appropriate to its Research Kind.
_避免混用_: Alpha Formula, provisional calculation, Research Batch

**Factor Evaluation**:
The assessment of an Alpha's predictive ranking and correlation quality over a
Research Period, pursued as a separate research question from a Strategy's portfolio outcome.
_避免混用_: Strategy Backtest, Factor curve, Alpha Values

**Factor Daily Observation**:
The correlation, group-return, and sample-coverage findings for one signal
Research Session and one Forward Return Label horizon.
_避免混用_: Alpha Values, individual Forward Return Labels, Strategy Daily Observation

**Label Maturation**:
The point when a signal-session Forward Return Label becomes resolvable because
its exit Research Session is available.
_避免混用_: Stored Label row, signal-date rewrite

**Rank IC**:
The daily cross-sectional Spearman correlation between valid Final Alpha Values
and one Forward Return Label horizon.
_避免混用_: Pearson IC, time-series correlation, pooled correlation

**IC**:
The daily cross-sectional Pearson correlation between valid Final Alpha Values
and one Forward Return Label horizon.
_避免混用_: Rank IC, regression coefficient, pooled correlation

**ICIR**:
The mean of a valid daily IC or Rank IC series divided by its sample standard
deviation.
_避免混用_: Strategy information ratio, t-statistic

**Effective Factor Sample**:
The Final Alpha Cross-Section members that also have a valid Forward Return Label
for one horizon.
_避免混用_: Universe Membership, Strategy holdings, imputed sample

**Final Alpha Cross-Section**:
The one instrument-to-score set remaining for a signal session after Research
Eligibility and any selected Industry Neutralization are applied.
_避免混用_: Horizon-specific Alpha, raw expression output

**Five-Quantile Return**:
The equal-weight Forward Return of five daily groups ordered from the lowest to
highest Alpha Values.
_避免混用_: Strategy portfolio, cumulative backtest return

**Top-Bottom Return**:
The Q5 return minus Q1 return for one signal session and Forward Return Label
horizon.
_避免混用_: Executable long-short Strategy, Net Return

**Forward Return Label**:
The Adjusted Research Price return attributed to signal session `t`, measured
from the `t+1` Open to the horizon's exit Open.
_避免混用_: Same-close return, Alpha input, implicit horizon

## Daily Tracking

**Daily Tracking**:
The forward-only simulated-portfolio process that extends a DailyTrack through later Research Sessions after an explicit DailyTrack Refresh. Later data arrivals do not rewrite completed tracking.
_避免混用_: Automatic updates, rolling backtest, live trading

**DailyTrack**:
A continuous simulated portfolio started from one successful Strategy Backtest, retaining that fixed Tracking Origin throughout its active, blocked, or stopped lifetime.
_避免混用_: ResearchRun, rolling backtest, live account

**DailyTrack Deletion**:
The explicit permanent removal of a stopped DailyTrack and its owned state.
_避免混用_: Stop, Research Deletion, automatic cascade

**DailyTrack Stop**:
The irreversible end of a DailyTrack, complete only when its active advance has ended and no further tracking result can be added.
_避免混用_: Pause, DailyTrack Deletion, retry

**Tracking Origin**:
The successful seed ResearchRun and its Terminal Strategy State from which a
DailyTrack continues. Its first investable Entry Open and Initial Cash remain
the comparison baseline.
_避免混用_: Activation date, a new all-cash portfolio, rolling origin

**Tracking Advance**:
One accepted extension of a DailyTrack through a fixed contiguous set of later Research Sessions, producing a complete new tracking result or leaving the previous result unchanged.
_避免混用_: ResearchRun, Data Refresh, partial result

**DailyTrack Refresh**:
The explicit request to advance an active DailyTrack that has newer data available and no unfinished advance.
_避免混用_: Data Refresh, viewing status, automatic tracking

**Tracking Advance Target**:
The oldest consecutive Research Sessions not yet included in the DailyTrack that one accepted Tracking Advance will cover.
_避免混用_: The entire current backlog, a changing target

**Tracking Progress**:
The latest completed Research Session of a DailyTrack, its remaining lag, and whether its requested advance is unfinished.
_避免混用_: A provisional result, elapsed-time completion

**Batch-Incremental Equivalence**:
The requirement that historical Research and successive Daily Tracking produce identical research findings from identical inputs and origin state.
_避免混用_: Research Batch, approximate similarity, a rolling backtest

## Strategy Execution

**Strategy**:
The portfolio decision rules that determine target instruments, allocations,
and changes over time.
_避免混用_: Alpha, Factor, Investment Hypothesis

**Strategy Program**:
Researcher-authored code expressing a Strategy's portfolio decision rules.
Python programs implement batch `compute(data, state)` returning Targets or Values,
with optional actual-account `decide(data, account, state)`. Each phase has separate
explicit durable memory. Numerical work uses bounded multi-date NumPy arrays;
author code must remain causal and invariant to partitioning. The generic Python
executor owns private sessions and resources, while the Strategy Adapter owns
trading observations, coordinates and outputs. See ADR-0258 and the Python guide.
_避免混用_: Alpha Formula, Strategy parameters, Simulation Conditions

**Direct Strategy**:
A Strategy whose program directly determines Target Decisions from available
research data and account observations.
_避免混用_: Framework Strategy, direct account modification, brokerage execution

**Framework Strategy**:
A Strategy composed from separately defined rules for eligible instruments,
Strategy Signals, portfolio construction, and risk adjustment.
_避免混用_: Direct Strategy, a parameter form, a separate simulation account

**Strategy Signal**:
A Strategy's time-scoped assessment of an instrument's investment opportunity,
used as an input to portfolio construction.
_避免混用_: Alpha Values, Target Decision, Simulated Order, Actual Holdings

**Simulation Conditions**:
The fixed Initial Cash baseline and execution, valuation, and cost assumptions
under which a Strategy account is simulated.
_避免混用_: Strategy, current account state, actual brokerage conditions

**Portfolio Weighting**:
The rule assigning Relative Target Weights to instruments in a Target Selection.
_避免混用_: Alpha ranking, Target Exposure, Actual Holdings

**Weighting Eligibility**:
The applicability of the selected Portfolio Weighting rule to a candidate at a
Target Selection Update, determining whether it can receive a Relative Target Weight.
_避免混用_: Research Eligibility, missing Canonical Data, execution eligibility

**Relative Target Weight**:
An instrument's intended share of a Target Selection's stock allocation before
Target Exposure is applied.
_避免混用_: Actual Holding weight, account-level target weight, Alpha Value

**Strategy Candidate Order**:
The deterministic order recorded in a Target Selection and used to prioritize
buy deficits when its allocation is restored.
_避免混用_: Source order, Factor quantile rank

**Holdings Count**:
The explicit maximum number of targets in a score-based Top-N selection.
_避免混用_: Actual Holdings Count, filled-position guarantee, mandatory limit for every Strategy Program

**Initial Cash**:
The fixed all-cash Gross and Net NAV baseline from which a Strategy Backtest
starts.
_避免混用_: Current cash, deployable cash after costs

**Rebalance**:
A Strategy-directed retargeting of stock and cash allocation before execution
constraints are applied.
_避免混用_: Selection Interval, every-session signal cohort, guaranteed trade

**Rebalance Trigger**:
A Strategy condition that calls for reconsidering stock and cash allocation.
_避免混用_: Data arrival, every-session evaluation, execution time, guaranteed trade

**Target Selection**:
The ranked stock list and Relative Target Weights established by the
latest Target Selection Update, retained even when the Strategy holds only cash.
_避免混用_: Actual Holdings, today's Alpha ranking, Target Exposure

**Target Selection Update**:
A Strategy-triggered refresh of Target Selection that forms a new allocation
target, even if the stock list is unchanged.
_避免混用_: Every Alpha evaluation, membership change only, filled order

**Target Portfolio**:
The intended per-instrument stock and cash allocation for one Rebalance before
execution constraints are applied.
_避免混用_: Actual Holdings, guaranteed allocation

**Target Decision**:
A Strategy's final decision to change portfolio allocation or individual
positions, or leave targets unchanged, at a Research Session.
_避免混用_: Intermediate portfolio proposal, Risk Adjustment, Simulated Order, Simulated Fill, automatic rebalancing to old targets

**Risk Adjustment**:
A risk-driven modification or restriction of proposed allocations or permitted
position changes within a Strategy.
_避免混用_: Strategy Signal, final Target Decision, Simulated Order, market execution constraint

**Target Exposure**:
The intended fraction of a Strategy account's net asset value allocated to
stocks, distinct from the fraction actually invested after execution constraints.
_避免混用_: Actual Holdings, guaranteed exposure, available cash

**Exposure Adjustment**:
A change in stock allocation requested by a changed Target Exposure from a
completed Research Session and attempted at the following Open, independently
of the Target Selection Update schedule.
_避免混用_: New stock selection, price-drift rebalancing, guaranteed allocation

**Exposure Reduction**:
An Exposure Adjustment that scales down Actual Holdings proportionally between
Target Selection Updates, subject to execution constraints.
_避免混用_: Equal-weight reset, immediate guaranteed liquidation, intraday trading

**Actual Holdings**:
The positions and cash actually retained by the simulated account after
execution constraints, fills and account adjustments.
_避免混用_: Target Portfolio, Target Decision, pending order

**Remaining Acquisition Cost**:
The acquisition value, including incurred buy-side Transaction Costs, still
attributed to an Actual Holding after proportional cost release on sales.
_避免混用_: Market value, realized sale proceeds, per-purchase lot selection

**Holding Cycle**:
One instrument's continuous holding episode from its first actual buy until
the position is fully removed.
_避免混用_: Research Period, signal validity, each additional purchase

**Holding Age**:
The number of Research Sessions held within the current Holding Cycle,
including the session of its first actual buy.
_避免混用_: Calendar days, signal age, age of the latest additional purchase

**Execution Share Quantity**:
The non-negative integer share coordinate used for Strategy orders and market
execution constraints.
_避免混用_: Adjusted Holding Units, broker share ledger

**Adjusted Holding Units**:
The possibly fractional quantity used with Adjusted Research Price to value an
Actual Holding through corporate actions.
_避免混用_: Execution Share Quantity, broker share balance

**Research Settlement**:
The synthetic cash value transferred when Adjusted Holding Units are removed by
a Strategy sale.
_避免混用_: Raw notional, broker settlement, company-action event

**Actual Holdings Count**:
The number of instruments with positive Execution Share Quantity after an open
execution cycle.
_避免混用_: Holdings Count, candidate count, order count

**Maximum Single-Name Weight**:
The largest Actual Holding value as a share of post-trade Net NAV.
_避免混用_: Target equal weight, configured cap

**Cash Ratio**:
Post-trade Net Cash divided by Net NAV.
_避免混用_: Cash target, Initial Cash

**Valuation Carry**:
The last valid Adjusted Research Price used only to value a confirmed
full-session-suspended Actual Holding.
_避免混用_: Forward fill, executable price, synthetic market bar

**Terminal Delisting Write-Off**:
The zero-value removal of an Actual Holding when effective terminal delisting makes its required Open unavailable.
_避免混用_: Forced sale, Valuation Carry, unexplained missing data

**Terminal Delisting Return**:
The synthetic `-100%` return used when explicit terminal delisting makes a valid
Forward Return Label exit unavailable.
_避免混用_: Observed zero-price trade, missing-entry return

**Board-Lot Rounding**:
The conversion of an intended order value into an exchange-valid integer
Execution Share Quantity.
_避免混用_: Fractional share, universal lot rule

**Child Order**:
One exchange-limit-compliant piece of a larger logical Strategy order.
_避免混用_: Partial fill, replacement order

**Execution Constraint**:
A quantity or available-cash restriction that reduces an intended Strategy trade
or prevents a Simulated Order from being submitted at its scheduled Open.
_避免混用_: Market Rejection, partial fill, infrastructure failure

**Simulated Order**:
A Strategy buy or sell instruction submitted under the Simulation Conditions,
whose outcome may be filled or blocked.
_避免混用_: Target Decision, Simulated Fill, brokerage order

**Simulated Fill**:
A completed execution of a Simulated Order with an execution quantity, price,
and Transaction Costs under the Simulation Conditions.
_避免混用_: Target Portfolio, Research Settlement, brokerage execution report

**Transaction Costs**:
The explicit fees charged to Simulated Fills under their frozen Simulation Conditions.
_避免混用_: Price Slippage, market impact, hidden fee

**Price Slippage**:
The modeled difference between a Simulated Fill price and its Raw Market
Price Open reference under the Simulation Conditions.
_避免混用_: Transaction Costs, observed intraday price path, live execution guarantee

**Transaction Cost Return Drag**:
Gross Cumulative Return minus Net Cumulative Return from the same fill path.
_避免混用_: Annualized drag, relative return ratio, total trading friction

**Turnover**:
The half-sum of absolute same-open changes in actual instrument and cash weights.
_避免混用_: Order count, target-weight change

**Selection Interval**:
The number of Research Sessions between scheduled Target Selection Updates.
_避免混用_: Rebalance Interval, natural-day interval, minimum time between trades

**Open Execution Model**:
The synthetic contract that attempts eligible Strategy orders using the next
Research Session's Raw Market Price Open as its execution reference.
_避免混用_: Intraday model, exact-Open fill guarantee, Adjusted Research Price

**Blocked Order**:
A Strategy order that cannot execute at its single scheduled Open and is not
retried or substituted.
_避免混用_: Pending order, partial fill

**Market Rejection**:
A logical Strategy order blocked by a governed price-limit or full-session
suspension condition.
_避免混用_: Insufficient cash, invalid data, below-lot omission

**Trading State**:
The classification of an instrument as having a valid traded session, a confirmed full-session suspension, or unavailable market evidence for a Research Session.
_避免混用_: Missing data assumed to be suspension, pending order

**Existing-Position Eligibility**:
A Strategy's assessment of whether an Actual Holding may remain in a newly
proposed Target Portfolio.
_避免混用_: Fixed selection schedule, immediate liquidation, permanent eligibility

## Strategy Results

**Strategy Backtest**:
The historical portfolio result produced by running a Strategy under fixed
Simulation Conditions over a Research Period.
_避免混用_: Factor Evaluation, broker statement

**Strategy Daily Observation**:
The minimal retained Strategy result for one Research Session.
_避免混用_: Position history, order ledger, fill ledger

**Trading Event Retention**:
The seven-day idle period during which a published Result or Tracking
Checkpoint's detailed trading diagnostics remain available, renewed by explicit
event reads. Expiry leaves its report, identity and continuation state intact.
_避免混用_: Result lifetime, full ResearchRun deletion, daily holding retention

**Daily Holding Observation**:
The actual per-instrument holdings and valuations at one Research Session's
reporting point, used to inspect a simulated Strategy account's behavior.
_避免混用_: Target Selection, Strategy Daily Observation, Terminal Strategy State

**Terminal Strategy State**:
The account, accumulated performance and Strategy state needed to continue
from the end of a Strategy Backtest or Tracking Advance, including pending
Target Decisions.
_避免混用_: The full trading history, one daily observation, account balances alone

**Gross NAV**:
Gross Cash plus the adjusted value of Actual Holdings on the same fill path
as Net NAV, before explicit Transaction Costs.
_避免混用_: Net NAV, Target Portfolio value, separately executed frictionless portfolio

**Net NAV**:
Net Cash plus the adjusted value of Actual Holdings after Transaction Costs.
_避免混用_: Gross NAV, pre-trade NAV

**Cumulative Return**:
Ending NAV divided by the common Initial Cash baseline, minus one.
_避免混用_: Annualized Return, summed daily return

**Annualized Return**:
The compound growth rate of a NAV series expressed on the research calendar’s annual basis.
_避免混用_: Cumulative Return, Annualized Volatility

**Net Excess NAV**:
Net NAV growth divided by one plus Benchmark Relative Return from the same
investable baseline.
_避免混用_: Return subtraction, Gross excess

**Annualized Excess Return**:
The compound growth rate of Net Excess NAV expressed on the research calendar’s annual basis.
_避免混用_: Difference of two annualized returns

**Maximum Drawdown**:
The largest peak-to-trough loss magnitude in the primary post-Open Net NAV
series over the Research Period.
_避免混用_: Gross drawdown, Risk Drawdown, single-session loss

**Annualized Volatility**:
The annualized sample standard deviation of consecutive Daily Net Returns.
_避免混用_: NAV-level volatility, Gross volatility

**Sharpe Ratio**:
The annualized mean Daily Net Return relative to its variability under the research risk-free-rate assumption.
_避免混用_: Compound growth divided by volatility, Gross Sharpe

**Calmar Ratio**:
Net Annualized Return divided by Maximum Drawdown.
_避免混用_: Sharpe Ratio, infinite zero-drawdown result

**Open NAV Cycle**:
The daily Strategy accounting sequence from pre-trade valuation through open
execution to the post-trade NAV observation.
_避免混用_: Close NAV, intraday marking

**Close Risk NAV**:
The net valuation of a Strategy account at a completed Research Session's Close,
used to observe and evaluate portfolio risk.
_避免混用_: Open NAV Cycle, primary performance observation, individual holding return

**Risk Drawdown**:
The decline of Close Risk NAV from its peak within the Strategy's current
risk cycle.
_避免混用_: Maximum Drawdown, individual holding return, permanent full-history peak

**Risk Recovery**:
The lifting of a Strategy's risk-imposed allocation restriction so that a new
Target Decision may again increase exposure.
_避免混用_: Automatic buyback, restored Actual Holdings, recovery to the historical NAV peak

**Backtest Start Baseline**:
The all-cash observation at the first Research Period Open before any Strategy
position exists.
_避免混用_: Warm-up position, first holding return

**Terminal Valuation**:
The final Research Period Open valuation after any due Strategy execution and
Transaction Costs, without a forced liquidation solely because the period ends.
_避免混用_: Valuation-only trading cutoff, hypothetical exit, unfinished observation

**Strategy Benchmark**:
The fixed CSI 300 Price Index used to compare Strategy performance over the same
Open-to-Open interval beginning at the first investable Entry Open.
_避免混用_: Selected-universe benchmark, configurable benchmark, total-return index

**Benchmark Level**:
The official CSI 300 Price Index Open point for one Research Session.
_避免混用_: Benchmark NAV, benchmark return, constituent average

**Benchmark Snapshot**:
The immutable history of Benchmark Levels selected by the accepted Dataset Head for Strategy Comparison. A prepared Snapshot becomes visible only with its complete Data Generation.
_避免混用_: Data Generation, a ResearchRun-specific benchmark

**Benchmark Relative Return**:
The Benchmark Level divided by its level at the first investable Entry Open,
minus one.
_避免混用_: Benchmark NAV, daily pct_chg, return since 2010

**Strategy Comparison**:
The comparison of fixed Strategy performance with the available Strategy Benchmark over the same entry-to-terminal Open interval.
_避免混用_: Strategy execution, Factor Evaluation

## Dataset and Market Data

**End-of-Day Research**:
Research over completed Shanghai and Shenzhen A-share Research Sessions using
daily-granularity information available after the session closes.
_避免混用_: Intraday research, real-time research, live trading

**Research Calendar**:
The ordered intersection of dates on which both the SSE and SZSE are open.
_避免混用_: Natural-day calendar, one-exchange union

**Research Session**:
One completed date in the Research Calendar.
_避免混用_: Calendar day, source row, intraday session

**Requested Research Dates**:
The inclusive natural-date range requested for a ResearchRun, within which its
Research Period is selected.
_避免混用_: Session indexes, inferred dates, Calculation Warm-up

**Research Period**:
The ordered Research Sessions inside Requested Research Dates and the sole
period reported by Factor Evaluation and Strategy Backtest.
_避免混用_: Complete history, Calculation Warm-up

**Calculation Warm-up**:
The Research Sessions before a Research Period required only to satisfy the
accepted research's calculation and Strategy dependencies.
_避免混用_: Research Period, reported results, pre-period trading

**Dataset Head**:
The currently accepted Data Generation available to new research.
_避免混用_: Historical research inputs, a ResearchRun result

**Data Generation**:
A mutually consistent collection of validated Canonical Data fixed as the input to accepted research.
_避免混用_: User-selectable data history, Result Bundle

**Dataset Coverage**:
The verified extent declared by one Dataset Family inside a Data Generation.
_避免混用_: Requested Research Dates, universal date range

**Market Coverage**:
The Dataset Coverage of end-of-day market families through one completed
Research Session.
_避免混用_: Financial Coverage, Research Period

**Benchmark Coverage**:
The Research Session extent for which the current Benchmark Snapshot can support
Strategy Comparison.
_避免混用_: Dataset Coverage, Data Generation, lagging benchmark, carried level

**Financial Coverage**:
The quality-bearing extent of accepted financial inputs, including discovery
progress, unresolved reports and gaps, with their disclosure and observed-revision
evidence limits.
_避免混用_: Complete historical revision evidence, non-null guarantee, market date range

**Financial Coverage Start**:
The first Research Session from which the bootstrap financial family can resolve
covered Source Financial Versions under its declared revision limits.
_避免混用_: Financial Discovery Baseline, earliest retained row, source request start

**Financial Discovery Baseline**:
The accepted financial observation boundary after which continuous announcement discovery begins.
_避免混用_: Financial Coverage Start, oldest retained report

**Financial Seed Fact**:
A pre-Coverage Financial Fact retained only to resolve a correct
Session-Aligned Financial Field within the declared Financial Coverage,
including prior-period components required by Statement-Derived TTM Fields.
_避免混用_: Earlier Financial Coverage, invented value

**Financial Research Readiness**:
The quality status indicating whether financial inputs are usable for research and whether known pending updates or discovery gaps remain.
_避免混用_: Complete Financial Coverage, a guarantee that every field has a value

**Dataset Bootstrap**:
The initial preparation of Canonical Data that establishes the first Data Generation available for research.
_避免混用_: Data Refresh, research admission

**Data Refresh**:
An Operator-requested update that prepares Market, Financial and Industry data, validates changed business data against the exact accepted predecessor, and publishes one complete validated Data Generation with its Benchmark Snapshot, confirms no change, or leaves the accepted version unchanged on failure. Unchanged immutable historical partitions reuse their accepted validation; a full stored-history audit is separate from Refresh.
_避免混用_: DailyTrack Refresh, ResearchRun, completed publication on submission

**Data Refresh Operation**:
The accepted fixed-date request, preparation progress, attempts and eventual publication outcome of one complete Data Refresh.
_避免混用_: Published Data Generation, an automatic recurring update

**Data Refresh Retry**:
A new attempt to complete a failed Data Refresh Operation with the same request, reusing only valid preparation from the same source Data Generation.
_避免混用_: A changed target date, reopening published data, partial publication

**Market Refresh**:
The Data Refresh preparation stage that advances end-of-day market families and the required Benchmark Snapshot.
_避免混用_: Financial Refresh, independent Dataset Head

**Financial Refresh**:
The Data Refresh preparation stage that checks actual structured disclosures, retries missing reports
and rotates through financial histories for revisions. Statements and indicators
retain independent coverage, and unsuccessful collection preserves accepted facts.
_避免混用_: Market Refresh, complete Financial Coverage, publication on collection

**Financial Disclosure Check**:
A review of structured disclosure evidence for specified report periods that
identifies reports actually published by the observation boundary.
_避免混用_: Financial statement values, completed Financial Refresh

**Financial Discovery Attempted Through**:
The latest Research Session checked by financial preparation, including any explicit discovery gaps. A complete Data Refresh can publish only when those gaps are resolved.
_避免混用_: Financial Discovery Complete Through, implicit success

**Financial Discovery Complete Through**:
The latest Research Session through which every required report-period disclosure
list has been checked without an unresolved Financial Discovery Gap.
_避免混用_: Financial Discovery Attempted Through, statement freshness

**Financial Discovery Gap**:
An incomplete or invalid disclosure-list response for a report period that leaves
some expected reports unknown.
_避免混用_: A known instrument’s failed update, complete discovery

**Financial Report Requirement**:
A disclosed report expected for an instrument, source endpoint and report period,
pending until accepted evidence contains that period. Different source publication
dates and nullable metrics do not imply a missing report.
_避免混用_: Financial Fact, announcement text, successful collection alone

**Canonical Data**:
The accepted market, reference, industry, and financial facts with governed meaning and information availability for research.
_避免混用_: Raw source observations, Research results

**Canonical Market Data**:
The accepted market and reference facts with defined units, meaning, and availability for research.
_避免混用_: Unvalidated source observations, Financial Facts

**Raw Market Price**:
The unadjusted nominal OHLC price quoted in CNY for one instrument and Research
Session.
_避免混用_: Adjusted Research Price, qfq price

**Adjusted Research Price**:
The corporate-action-continuous price coordinate used for Alpha and return
calculations rather than market execution.
_避免混用_: Raw Market Price, quoted execution price

**Source Adjustment Factor**:
The positive dated adjustment fact associated with an instrument and Research Session.
_避免混用_: Adjusted Research Price, Strategy parameter

**Adjustment Scale**:
The same-session scale applied to Raw Market Price to produce Adjusted Research
Price.
_避免混用_: Latest-factor anchor, Raw Market Price

**Field Catalog**:
The inventory of Canonical Fields and their research meaning.
_避免混用_: Alpha Authoring Catalog, source documentation

**Canonical Field**:
A named kind of Canonical Data with a fixed meaning, unit, observation grain, and information-availability rule.
_避免混用_: Source column label, a change to the field’s meaning

**Dataset Family**:
A group of Canonical Fields sharing the same instrument scope, observation grain, and information-availability semantics.
_避免混用_: A data supplier, one universal table of facts

**Instrument Identity**:
The stable identity of one supported market instrument across its Canonical Data and research results.
_避免混用_: Display name, one market observation

**Point-in-Time Financial Data**:
Financial facts visible only from their governed disclosure and observation dates, so later information cannot become available to earlier research.
_避免混用_: A current statement treated as historical, rewritten tracking history

**Source Financial Version**:
One financial statement version actually observed from the data source, together with its reporting, publication, and first-observation context.
_避免混用_: An invented revision, Financial Fact, a current-only statement

**Financial Fact**:
One nullable Canonical numeric measurement from a Source Financial Version with
its reporting and availability context.
_避免混用_: Filled zero, daily Alpha field

**Consolidated Reporting Scope**:
The reporting boundary that combines a listed parent and controlled subsidiaries
while preserving parent-owner attribution.
_避免混用_: Parent-only statement, mixed scope

**Session-Aligned Financial Field**:
A Canonical financial field that resolves to at most one value per Instrument
Identity and Research Session under its governed availability rules and
revision-evidence limits.
_避免混用_: Raw statement column, implicit latest report, complete historical revision evidence

**Latest Annual Financial Field**:
A Session-Aligned Financial Field that selects the latest available full-year
Financial Fact.
_避免混用_: TTM field, latest interim report

**Latest Reported Stock Field**:
A Session-Aligned Financial Field that selects the latest available
period-end stock Financial Fact regardless of report period or source statement.
_避免混用_: Annual-only stock, period average

**Statement-Derived TTM Field**:
A Session-Aligned Financial Field measuring a trailing twelve-month flow ending
at a visible report period, reconstructed from period- and scope-matched Source
Financial Versions available to that Research Session.
Direct arithmetic between two such flows is missing when their twelve-month
windows differ.
_避免混用_: Latest Annual Financial Field, trading-session rolling sum, vendor-defined TTM indicator

**Announcement-Aligned Financial History**:
Retrospective supplier financial observations placed after their reported
publication dates for research, with explicit limits on evidence of the values
originally available and their subsequent revisions.
_避免混用_: Complete Point-in-Time Financial Data, observed historical version chain

**Financial Field Applicability**:
The explicit company-type set for which a Session-Aligned Financial Field has a
comparable meaning.
_避免混用_: Hidden company filter, zero fill

## Universe and Industry

**Universe Base Pool**:
The point-in-time set of ordinary SSE and SZSE A-shares eligible for liquidity
ranking before research-specific filters are applied.
_避免混用_: Current-listed-only list, Research Eligibility

**Liquidity Universe**:
A daily ranked selection from the Universe Base Pool based on trailing completed
session turnover amount.
_避免混用_: Static stock list, index constituents, tradability filter

**Liquidity Rank**:
The unique deterministic position of one instrument in a daily Liquidity
Universe ordering.
_避免混用_: Source order, independent Top-N rank

**Liquidity Observation Window**:
The governed completed-session history used to calculate one instrument's
Liquidity Rank.
_避免混用_: Last non-missing observations, silent zero fill

**Universe Membership**:
The ranked instruments selected by one Liquidity Universe for one Research
Session.
_避免混用_: Universe definition, permanent member list

**Research Eligibility**:
The downstream decision about which Universe Membership instruments may enter a
signal session's Alpha, Factor, and new-buy calculations.
_避免混用_: Liquidity ranking, permanent exclusion

**Industry Classification**:
The point-in-time primary SW2021 industry path of an instrument for a Research Session.
_避免混用_: Raw overlapping memberships, current industry applied to all history, Liquidity Universe

**Market Indicator**:
A Research Session series describing a defined market population, with the same
observation available to every instrument in a research calculation.
_避免混用_: Individual instrument price, Alpha Values, Strategy Benchmark

**Industry Indicator**:
A Market Indicator derived from observations for a specified industry under
point-in-time Industry Classification and an explicit member population.
_避免混用_: Industry Classification, Industry Neutralization, published industry index

**Industry Neutralization**:
The optional cross-sectional demeaning of Alpha Values within each instrument's
point-in-time SW2021 L1 industry.
_避免混用_: Separate Research Kind, automatic neutralization

## Researcher Plans and Subscriptions

**Researcher Plan**:
The free or paid offering that defines a Researcher's permitted Research,
Daily Tracking, and Research Agent usage, with shared product capabilities across plans.
_避免混用_: ResearchSpec, Research Execution Opportunity, team plan

**Researcher Quota**:
The personal usage and capacity limits assigned to one Researcher by their
Researcher Plan, shared by their direct actions and actions delegated to a Research Agent.
_避免混用_: Usage already consumed, Research Execution Opportunity, model provider balance

**Researcher Subscription**:
A recurring monthly purchase of a Researcher Plan for exactly one
Researcher, who may have only one effective paid subscription at a time and cannot
share or transfer its Researcher Quota.
_避免混用_: Login Session, Research Ownership, shared team subscription

**Free Researcher Plan**:
A Researcher Plan providing ongoing, limited Research, Daily Tracking, and
Research Agent use without a subscription payment.
_避免混用_: Time-limited trial, paid Researcher Subscription

**Researcher Quota Day**:
The Asia/Shanghai calendar day to which a Researcher's research submission and
AI compute allowances apply, independently of monthly subscription billing.
_避免混用_: Billing period, Research Session, rolling twenty-four-hour allowance

**Research Run Allowance**:
The daily allowance for quota-consuming ResearchRuns, counting each Research
Batch Item separately and excluding failed ResearchRuns from consumption.
_避免混用_: Raw submission count, Research Batch count, Research Execution Opportunity

**Research Quota Reservation**:
The portion of Research Run Allowance temporarily held by an admitted unfinished
ResearchRun, released without consumption when that ResearchRun ultimately fails.
_避免混用_: Confirmed consumption, extra compensation allowance, another attempt of the same ResearchRun

**AI Compute Budget**:
The US-dollar-denominated allowance for a Researcher's model usage within one
Researcher Quota Day, including generation, memory processing, and title generation.
Costs finally assigned to the platform are excluded from this allowance.
_避免混用_: Message count, Token allowance, model provider balance

**AI Budget Reservation**:
The portion of AI Compute Budget held for a model call whose actual usage has not
yet been settled, distinct from confirmed consumption.
_避免混用_: Confirmed model cost, subscription payment, additional allowance

**DailyTrack Capacity**:
The number of DailyTracks entitled to further tracking under a Researcher Plan;
retained DailyTracks can exceed this number after a plan reduction.
_避免混用_: Retained DailyTrack count, DailyTrack Refresh count, daily creation allowance

**DailyTrack Selection**:
The Researcher's persistent choice of retained DailyTracks entitled to further
tracking within their current DailyTrack Capacity after a plan reduction.
Unselected tracks remain retained without permission for further advances.
_避免混用_: DailyTrack Stop, DailyTrack Deletion, execution concurrency

**Subscription Expiry**:
The end of a Researcher's paid plan entitlement and return to the Free Researcher
Plan, preserving Research Ownership and access to retained research results.
_避免混用_: Researcher Deactivation, Research Deletion, DailyTrack Stop, cancellation request

**Paid Plan Entitlement**:
A Researcher's confirmed right to a Researcher Plan's allowances for a paid
period, which can differ from the plan selected for the next billing period.
Its availability depends on the supporting payment, independently of other paid periods.
_避免混用_: Checkout completion page, next renewal plan, Research Ownership

**Scheduled Plan Downgrade**:
A lower Researcher Plan chosen for the next billing period while the current
Paid Plan Entitlement remains available until its paid period ends.
_避免混用_: Immediate entitlement reduction, subscription cancellation, quota reset
