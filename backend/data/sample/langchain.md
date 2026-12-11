# LangChain 组件笔记

## LangChain 是什么

LangChain 是一个用于构建大模型应用的开源框架。
它不训练模型，而是把「调用模型」这件事拆成一组可组合的标准组件。

需要区分三个层次，它们的职责完全不同：

- FastAPI 是 Web 与 HTTP 后端框架
- LangChain 是 LLM 应用组件与集成层
- LangGraph 是有状态的工作流编排层

把三者混为一谈是初学者最常见的认知错误。
LangChain 不是 Web 框架，LangGraph 也不是向量数据库。

## 核心组件

### 模型层

LangChain 把模型统一抽象成 Runnable 对象。
ChatOpenAI 是最常用的类，它兼容所有遵循 OpenAI 协议的模型服务。

因此国内的 DeepSeek、通义、智谱、硅基流动等，都可以直接用同一个类，
只需要修改 base_url 和 model 两个参数，不需要换库。

模型有三种调用方式：

- invoke 是同步调用，会阻塞当前线程
- ainvoke 是异步调用，在 FastAPI 里必须使用这个
- stream 是流式输出，是服务端推送事件的基础

### 提示词层

ChatPromptTemplate 用于把消息变成带变量的模板。
模板里的花括号变量在运行时填充，这样提示词就不用写死在代码里。

MessagesPlaceholder 是一个特殊占位符，用来给历史消息留位置。
它是 LangChain 记忆机制的底层实现。
后面接入多轮对话时，框架就是往这个插槽里自动塞历史消息。

需要注意的是，如果模板正文里要出现真正的花括号，
必须写成双花括号来转义，否则会被当成变量而报错。

### 输出解析层

模型返回的是 AIMessage 对象，取文本要访问 content 属性。
StrOutputParser 可以直接把 AIMessage 转成字符串。
PydanticOutputParser 则可以把模型输出转成带类型校验的对象。

还有一种更现代的做法是 with_structured_output。
它不依赖提示词约束，而是由服务端保证输出格式，可靠性更高。
但不是所有模型服务都支持，需要实测确认。

### 链式组合

LangChain 用管道符把组件串起来：

chain 等于 prompt 管道 llm 管道 StrOutputParser

这些组件的共同点是都实现了 Runnable 接口，
所以任意组合之后仍然是 Runnable，可以继续参与下一层组合。

## 在 RAG 中的角色

在检索增强生成场景里，LangChain 提供这些组件：

- Document Loader 负责读取文件
- Text Splitter 负责切分文本
- Embeddings 负责把文本转向量
- VectorStore 负责向量存储与检索

完整的 RAG 链通常写成：

检索器管道提示词管道模型管道解析器

需要特别注意的是，检索结果和用户问题必须并行传给提示词，
所以要用字典结构把两路输入合并，不能简单地把检索器直接接到提示词上。

## 依赖管理

LangChain 拆成了很多独立的包，按需安装即可。

需要注意的是，有些包之间没有依赖关系。
例如文本切分器是独立包，安装主包不会自动带上它，
必须单独安装，否则会报模块找不到的错误。
