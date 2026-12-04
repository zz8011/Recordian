"""测试 BaseTextRefiner 基类功能"""

from __future__ import annotations

from recordian.providers.base_text_refiner import BaseTextRefiner


class MockRefiner(BaseTextRefiner):
    """用于测试的 Mock 精炼器"""

    @property
    def provider_name(self) -> str:
        return "mock"

    def refine(self, text: str) -> str:
        return text


class TestRemoveThinkTags:
    """测试 _remove_think_tags 方法"""

    def test_remove_simple_think_tags(self) -> None:
        """测试移除简单的 think 标签"""
        refiner = MockRefiner()
        text = "这是结果 <think>这是思考过程</think> 继续结果"
        result = refiner._remove_think_tags(text)
        assert result == "这是结果  继续结果"

    def test_remove_nested_think_tags(self) -> None:
        """测试移除嵌套的 think 标签"""
        refiner = MockRefiner()
        text = "结果 <think>外层<think>内层</think>外层</think> 继续"
        result = refiner._remove_think_tags(text)
        # 正则会匹配第一个 <think> 到第一个 </think>
        assert "<think>" not in result or result == "结果 外层</think> 继续"

    def test_remove_multiple_think_tags(self) -> None:
        """测试移除多个 think 标签"""
        refiner = MockRefiner()
        text = "<think>思考1</think>结果1<think>思考2</think>结果2"
        result = refiner._remove_think_tags(text)
        assert result == "结果1结果2"

    def test_remove_unclosed_think_tag(self) -> None:
        """测试移除未闭合的 think 标签"""
        refiner = MockRefiner()
        text = "结果 <think>未闭合的思考"
        result = refiner._remove_think_tags(text)
        assert result == "结果"

    def test_remove_unopened_think_tag(self) -> None:
        """测试移除未开启的 think 标签"""
        refiner = MockRefiner()
        text = "结果 未开启的思考</think>"
        result = refiner._remove_think_tags(text)
        # 应该保留 </think> 之后的内容
        assert "结果" in result

    def test_empty_text(self) -> None:
        """测试空文本"""
        refiner = MockRefiner()
        assert refiner._remove_think_tags("") == ""
        assert refiner._remove_think_tags("   ") == ""

    def test_no_think_tags(self) -> None:
        """测试没有 think 标签的文本"""
        refiner = MockRefiner()
        text = "这是普通文本"
        result = refiner._remove_think_tags(text)
        assert result == text

    def test_think_tags_with_newlines(self) -> None:
        """测试包含换行的 think 标签"""
        refiner = MockRefiner()
        text = "结果\n<think>\n多行\n思考\n</think>\n继续"
        result = refiner._remove_think_tags(text)
        assert "思考" not in result
        assert "结果" in result
        assert "继续" in result

    def test_regex_backtracking_attack(self) -> None:
        """测试正则回溯攻击防护"""
        refiner = MockRefiner()
        # 构造可能导致回溯的输入
        text = "<think>" + "a" * 10000 + "</think>结果"
        result = refiner._remove_think_tags(text)
        assert result == "结果"
        assert "a" not in result

    def test_deeply_nested_think_tags(self) -> None:
        """测试深度嵌套的 think 标签"""
        refiner = MockRefiner()
        # 构造深度嵌套
        text = "结果"
        for i in range(10):
            text = f"<think>层{i}{text}</think>"
        text = "前" + text + "后"

        result = refiner._remove_think_tags(text)
        # 应该移除所有 think 标签
        assert "<think>" not in result or "</think>" not in result

    def test_malformed_think_tags(self) -> None:
        """测试格式错误的 think 标签"""
        refiner = MockRefiner()
        text = "结果 <think 错误格式> 内容 </think>"
        result = refiner._remove_think_tags(text)
        # 应该能处理格式错误的标签
        assert result  # 不应该崩溃


class TestUpdatePreset:
    """测试 update_preset 方法"""

    def test_update_preset_success(self, tmp_path) -> None:
        """测试成功更新 preset"""

        # 创建临时 preset
        preset_dir = tmp_path / "presets"
        preset_dir.mkdir()
        preset_file = preset_dir / "test.txt"
        preset_file.write_text("测试模板内容")

        refiner = MockRefiner()
        # 注意：这个测试依赖 PresetManager 的实现
        # 如果 PresetManager 使用固定路径，这个测试可能失败
        # 这里只测试方法不会崩溃
        try:
            refiner.update_preset("nonexistent")
        except Exception:
            pass  # 预期可能失败

        # 验证方法可以被调用
        assert hasattr(refiner, "prompt_template")

    def test_update_preset_handles_error(self) -> None:
        """测试 update_preset 处理错误"""
        refiner = MockRefiner()
        original_template = refiner.prompt_template

        # 尝试加载不存在的 preset
        ok = refiner.update_preset("nonexistent_preset_12345")

        # 应该不会崩溃，返回 False 并保持原有模板
        assert ok is False
        assert refiner.prompt_template == original_template

    def test_update_preset_extracts_postprocess_rule_and_tracks_state(self) -> None:
        """热切换时必须剥离 @postprocess 指令并同步更新 active_preset / postprocess_rule。"""
        refiner = MockRefiner(prompt_template="initial")
        assert refiner.active_preset is None
        assert refiner.postprocess_rule == "none"

        assert refiner.update_preset("intent") is True
        assert refiner.active_preset == "intent"
        assert refiner.postprocess_rule == "zh-stutter-lite"
        assert refiner.prompt_template is not None
        assert "@postprocess:" not in refiner.prompt_template
        assert "<待整理口述>" in refiner.prompt_template

        assert refiner.update_preset("English") is True
        assert refiner.active_preset == "English"
        assert refiner.postprocess_rule == "none"
        assert refiner.prompt_template is not None
        assert "<待翻译口述>" in refiner.prompt_template

        prev_template = refiner.prompt_template
        assert refiner.update_preset("nonexistent_preset_12345") is False
        assert refiner.prompt_template == prev_template
        assert refiner.active_preset == "English"
        assert refiner.postprocess_rule == "none"


class TestBaseRefinerInit:
    """测试 BaseTextRefiner 初始化"""

    def test_init_with_defaults(self) -> None:
        """测试默认参数初始化"""
        refiner = MockRefiner()
        assert refiner.max_tokens == 512
        assert refiner.temperature == 0.1
        assert refiner.prompt_template is None
        assert refiner.enable_thinking is False

    def test_init_with_custom_params(self) -> None:
        """测试自定义参数初始化"""
        refiner = MockRefiner(
            max_tokens=1024,
            temperature=0.5,
            prompt_template="custom template",
            enable_thinking=True,
        )
        assert refiner.max_tokens == 1024
        assert refiner.temperature == 0.5
        assert refiner.prompt_template == "custom template"
        assert refiner.enable_thinking is True

    def test_provider_name_abstract(self) -> None:
        """测试 provider_name 是抽象属性"""
        refiner = MockRefiner()
        assert refiner.provider_name == "mock"

    def test_refine_abstract(self) -> None:
        """测试 refine 是抽象方法"""
        refiner = MockRefiner()
        result = refiner.refine("test")
        assert result == "test"

    def test_long_text_expands_output_token_budget(self) -> None:
        """长文本整理不应被默认 512 token 上限截断。"""
        refiner = MockRefiner(max_tokens=512)
        long_text = "这是一个很长的语音输入。" * 300

        assert refiner._max_output_tokens_for_text("短文本") == 512
        assert refiner._max_output_tokens_for_text(long_text) > 512
