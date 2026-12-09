"""Read-only starter emails shown to every Wismail account.

These examples contain no account-owned media or attachments. Selecting one only
prefills the editor; it is saved under the user's account after they submit it.
"""

REFERENCE_TEMPLATES = (
    {
        "id": "first-contact",
        "category": "客户开发",
        "name": "初次联系",
        "summary": "简洁介绍合作方向，邀请对方回复需求。",
        "subject": "关于【产品或服务】的合作交流",
        "body_html": (
            "<p>您好，{{姓名}}：</p>"
            "<p>我是【公司名称】的【您的姓名】。了解到贵司正在关注【相关场景】，想向您介绍我们在【产品或服务】方面的经验。</p>"
            "<p>我们可以根据您的需求提供【具体方案或资料】。如果您愿意，我可以先发一份简要介绍，供您判断是否合适。</p>"
            "<p>期待您的回复。<br>【您的姓名】<br>【公司名称】</p>"
        ),
        "replace": "公司名称、产品或服务及合作场景",
    },
    {
        "id": "product-overview",
        "category": "产品介绍",
        "name": "产品资料介绍",
        "summary": "用适用场景和关键资料说明产品，避免空泛宣传。",
        "subject": "【产品名称】资料与适用场景",
        "body_html": (
            "<p>您好，{{姓名}}：</p>"
            "<p>根据您关注的【项目或应用场景】，整理了【产品名称】的简要信息：</p>"
            "<ul><li>适用场景：【具体场景】</li><li>主要规格：【经核实的规格】</li>"
            "<li>可提供资料：【手册、案例或检测报告】</li></ul>"
            "<p>如果您能告知计划使用的环境和数量，我可以进一步整理适合的资料。</p>"
            "<p>祝好，<br>【您的姓名】<br>【公司名称】</p>"
        ),
        "replace": "产品名称、规格、资料及适用场景",
    },
    {
        "id": "quotation-followup",
        "category": "客户跟进",
        "name": "报价后跟进",
        "summary": "确认资料是否收到，并留下明确的回复入口。",
        "subject": "跟进【项目名称】的报价资料",
        "body_html": (
            "<p>您好，{{姓名}}：</p>"
            "<p>此前发送了【项目名称】的报价资料，想确认您是否已收到，以及内容是否覆盖了您关心的规格和交付要求。</p>"
            "<p>如果需要调整【数量、配置或交期】，请直接回复这封邮件，我会根据您确认的信息更新方案。</p>"
            "<p>感谢您的时间。<br>【您的姓名】<br>【公司名称】</p>"
        ),
        "replace": "项目名称、报价情况及可调整事项",
    },
    {
        "id": "event-invitation",
        "category": "活动邀请",
        "name": "展会或活动邀约",
        "summary": "交代时间、地点和交流主题，方便对方决定是否参加。",
        "subject": "邀请您参加【活动名称】",
        "body_html": (
            "<p>您好，{{姓名}}：</p>"
            "<p>我们将参加【活动名称】，欢迎您到现场交流【产品或行业话题】。</p>"
            "<ul><li>时间：【日期与时区】</li><li>地点：【地址及展位号】</li>"
            "<li>现场内容：【具体展示或交流主题】</li></ul>"
            "<p>如果您计划到场，可以回复方便的时间，我们会提前安排同事接待。</p>"
            "<p>期待与您见面。<br>【您的姓名】<br>【公司名称】</p>"
        ),
        "replace": "活动名称、时间、地点、展位及现场内容",
    },
    {
        "id": "relationship-checkin",
        "category": "客户维护",
        "name": "合作近况问候",
        "summary": "了解使用反馈和后续计划，保持自然联系。",
        "subject": "关于【项目或合作事项】的近况",
        "body_html": (
            "<p>您好，{{姓名}}：</p>"
            "<p>距离上次沟通【项目或合作事项】已有一段时间，想了解目前的进展，以及您在使用或规划中是否遇到新的问题。</p>"
            "<p>如果需要补充【资料或支持内容】，欢迎直接回复，我会协助整理。</p>"
            "<p>祝工作顺利，<br>【您的姓名】<br>【公司名称】</p>"
        ),
        "replace": "项目或合作事项、资料及支持内容",
    },
)

REFERENCE_BY_ID = {item["id"]: item for item in REFERENCE_TEMPLATES}
