# 沪深主板放量扫描

本版本基于 daily_stock_analysis 的 c3baa06。只改云端定时入口，原“每日股票分析”保留手动运行。新任务不读取 STOCK_LIST。Web、桌面端和 Docker 没有新增开关。

## 在自己的 Fork 中启用

1. 将交付包中的同名文件按原目录放在仓库根目录，包含隐藏的 .github。使用 GitHub 网页编辑或本地 Git 将变更保存到默认分支。若 Fork 版本不同，原 00-daily-analysis.yml 只需移除 schedule 段，避免 18 点另发一次。不要将密钥写入文件。
2. 打开 Settings → Secrets and variables → Actions。Secrets 下添加 TUSHARE_TOKEN 和 FEISHU_WEBHOOK_URL。签名和关键词校验分别用 FEISHU_WEBHOOK_SECRET 和 FEISHU_WEBHOOK_KEYWORD。先只配置这几项就能跑规则版。
3. Tushare 需要 trade_cal、stock_basic、daily 和 [fina_indicator](https://tushare.pro/document/2?doc_id=79) 权限，财务接口要求至少 2000 积分。每次请求约 60 个历史交易日的日线，另按技术候选逐股查财报。现价和当日量来自腾讯公开快照，网络、访问区域及限流可能影响覆盖。全体行情覆盖不足 95% 则停止并告警。部分财务请求失败会标注不完整，并将任务标为失败。财务字段缺失、报告过旧、历史不连续的股票跳过。
4. 可选百炼。Secrets 添加 LLM_DASHSCOPE_API_KEY。Variables 添加 LLM_DASHSCOPE_MODELS，填控制台可用的一个模型 ID，多个只用首个。LLM_DASHSCOPE_BASE_URL 选填，默认北京 https://dashscope.aliyuncs.com/compatible-mode/v1 ，新加坡填 https://dashscope-intl.aliyuncs.com/compatible-mode/v1 。密钥须匹配[地域和地址](https://help.aliyun.com/zh/model-studio/base-url)。仅使用支持 OpenAI 兼容 chat/completions 的模型。启用后将入选个股报告逐只发给模型，可能计费。模型只补充风险说明，超时或失败保留规则结果。
5. 在 Actions 启用工作流，选择“沪深主板放量扫描” → Run workflow。交易日午休选 noon，15 点以后当天选 close。非交易日静默，时段错误或数据故障会尝试发出告警。自动触发按北京时间 11:40 和 15:30，排队与执行会推迟送达。午间延迟至开盘后不会使用下午的快照冒充午盘。停用可在工作流菜单选 Disable workflow。
6. 本地验证用 Python 3.13，先执行 python -m pip install -r scripts/mainboard-requirements.txt，再执行 python -m unittest discover -s tests -p test_mainboard.py。实际运行需先设置环境变量，再执行 python -m scripts.mainboard_scan close，会发送飞书。

## 规则和读法

- 股票池取沪深主板普通 A 股，剔除 ST、退市标记、上市不足 365 天及近 60 个交易日记录不全的股票。前 20 日日均成交额至少 1 亿元。
- 财务硬门槛为最近连续两年扣非利润为正，最近年报 ROE ≥ 12%、每股经营现金流为正。最新报告扣非盈利、总营收及扣非利润同比增长均 ≥ 5%、负债率 ≤ 60%。只取昨日及以前披露的财报，年报最多回看 490 天，最新报告最多 210 天。统一门槛会排除许多高杠杆金融企业。为节省接口调用，先算技术条件，财务不达标一律不推。
- 日 K 以当日为价格基准按除权参考价衔接。当天最新价需高于开盘价和昨收。当前累计成交量必须同时 ≥ 前 20 日、前 30 日各自平均全天量的 2 倍，均不含当天。午间使用上午实际成交量，标准偏严，午间信号可能收盘失效。
- 底部暂定义为昨收位于过去 60 日最高与最低价区间的下方 35%。以下任一形态可入选，均线包含当前价格，前期高低点不含当天。
  - 底部双突破要求昨日收盘不高于两条线，今天放量同时突破下降趋势线与水平压力位。前 60 日内，波峰须高于左侧两日高点且不低于右侧两日高点。由近及远选取一对间隔至少 5 个交易日、后峰低至少 2% 的波峰连线，从首峰至昨天不得有最高价穿过该线。延伸至今天即为下降趋势线价位。水平压力位取前 10 日最高价。飞书显示两条线的价格，取较高者作为测算目标和判断失效的突破位。
  - 底部弱转强要求昨收低于 5 个交易日前、昨收不高于当时 MA5，今天突破 MA5 和前 3 日高点。
  - 大区间突破要求前 60 日最高价相对最低价涨幅 ≤ 35%，今天突破区间最高价。
- 目标按突破位加区间高度的 0.5 倍和 1 倍推算。三种形态依次取前 10、5、60 日低点为下界。多形态按上述顺序取首项测算，全部理由保留。已越过的目标不再显示，收盘跌回突破位下方视为失效。例子中突破位 10.40、区间低点 9.60，参考目标为 10.80、11.20 元。
- 每期按代码排序，每 5 只一页，全部推送，无符合项也报告。午间与收盘独立扫描，可能重复。报告使用中文，适用于日线观察，无自动交易、持仓管理、业绩回测或收益承诺。阈值入口在 src/mainboard_rules.py 的 Rules，形态公式在 technical。
