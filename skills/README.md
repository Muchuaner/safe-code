# 可选 Skills

这里收录可以装到服务器上、供 Claude Code 使用的 Skill。它们不随客户端自动安装，按下面的命令复制一次即可；之后在对话里直接描述需求，Claude 会自动调用。

| Skill | 用途 |
| --- | --- |
| [seed-audio](seed-audio/SKILL.md) | 用火山方舟 Doubao-Seed-Audio-1.5 给视频配音效：每个声音单独生成，按画面时间精确摆放，垫在原旁白下面 |

## 安装

在服务器上执行（已有同名目录时先自行备份）：

```bash
git clone --depth 1 https://github.com/Muchuaner/safe-code /tmp/safe-code-skills
mkdir -p ~/.claude/skills
cp -r /tmp/safe-code-skills/skills/seed-audio ~/.claude/skills/
rm -rf /tmp/safe-code-skills
```

新开一个会话后生效。只需要 Python 3.8 及以上，不用安装任何第三方库。

## seed-audio 的准备工作

1. **开通模型并保存 API Key。** 在[火山方舟控制台](https://console.volcengine.com/ark)开通 `Doubao-Seed-Audio-1.5`，创建 API Key，然后在服务器上保存：

   ```bash
   mkdir -p ~/.config/seed-audio && chmod 700 ~/.config/seed-audio
   read -rs -p "API Key: " k && printf '%s' "$k" > ~/.config/seed-audio/key && chmod 600 ~/.config/seed-audio/key
   ```

2. **（可选）准备一个私有存储桶。** 只有让模型“看着视频”一次生成整段声音时才需要，默认的“逐个音效生成再摆放”流程不需要。接口只接受公网 https 链接或 `tos://` 地址的视频，所以本地视频要先放进你自己的对象存储 TOS：
   - 在 TOS 控制台创建存储桶，地域选华北2（北京），权限选私有。
   - 在访问控制里新建一个只有编程访问的子用户，只授予 TOS 权限，创建 AccessKey。不要使用主账号密钥。
   - 写入配置并设置自动清理（上传的视频 1 天后自动删除）：

   ```bash
   cat > ~/.config/seed-audio/tos.json <<'JSON'
   {"bucket": "你的桶名", "region": "cn-beijing", "ak": "AccessKey ID", "sk": "Secret Access Key"}
   JSON
   chmod 600 ~/.config/seed-audio/tos.json
   python3 ~/.claude/skills/seed-audio/seed_audio.py tos-setup
   ```

3. **视频所在的机器装好 ffmpeg。**

## 使用

把视频路径告诉 Claude，说“给这个视频配音效”。它会保留原旁白，列出画面里每个动作、数字和标题的时间，逐个生成音效并对齐，最后给出“旁白 + 音效”的预览、单独的音效轨、全部素材和时间表。哪个声音不满意，直接点名让它重做那一个。

## 费用与隐私

- 生成按输出音频的秒数计费，由你的火山账户支付。一个 15 秒、约 20 个音效的视频大约计费 45 秒；重做单个音效计 2–4 秒，重新混音不计费。
- 密钥只保存在服务器的 `~/.config/seed-audio/` 下。逐个生成音效时只发送文字描述，视频不会离开你的机器；只有一次生成整段的模式会把视频上传到你自己的私有存储桶。
- Claude 听不到声音。时间和音量是测量出来的，音色需要你自己听过再确认。
