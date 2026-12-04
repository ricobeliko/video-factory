import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.models.schema import VideoAspect, VideoParams
from app.services import (
    autonomous_production,
    autopilot,
    llm,
    operator_console,
    post_for_me,
    profile_manager,
    short_growth,
    video,
)


class TestShortGrowthStage3(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "vf_short_growth_test.db")
        profile_manager.init_profile_db(self.db_path)
        profile_manager.ensure_default_profile(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_1_load_channel_outliers_resolves_real_file_and_blocks_traversal(self):
        data = short_growth.load_channel_outliers(profile_slug="dose-diaria-de-internet")
        self.assertIsNotNone(data)
        self.assertEqual(data.get("channel"), "dose-diaria-de-internet")
        self.assertEqual(len(data.get("outliers", [])), 10)

        data_default = short_growth.load_channel_outliers(profile_id="default")
        self.assertIsNotNone(data_default)
        self.assertEqual(data_default.get("youtubeChannelId"), "UCss-ng7mkGuB2v-5KKtIN9A")

        # Bloqueio de path traversal fora do repositório
        outside = short_growth.resolve_outliers_path(outliers_file="../../Windows/win.ini")
        self.assertIsNone(outside)

    def test_2_sanitize_growth_title_removes_blocked_cliches(self):
        t1 = short_growth.sanitize_growth_title(
            "Acender a luz gasta mais energia? A verdade revelada!"
        )
        self.assertNotIn("verdade revelada", t1.lower())
        self.assertEqual(t1, "Acender a luz gasta mais energia?")

        t2 = short_growth.sanitize_growth_title(
            "Pinguins são fiéis para sempre? A verdade vai te chocar!"
        )
        self.assertNotIn("vai te chocar", t2.lower())
        self.assertEqual(t2, "Pinguins são fiéis para sempre?")

        t3 = short_growth.sanitize_growth_title(
            "Acordar um sonâmbulo MATA? A verdade que ninguém te conta!"
        )
        self.assertNotIn("ninguém te conta", t3.lower())
        self.assertEqual(t3, "Acordar um sonâmbulo MATA?")

        t4 = short_growth.sanitize_growth_title(
            "O QUARTO SECRETO dos aviões que passageiros NUNCA veem!"
        )
        self.assertEqual(t4, "O QUARTO SECRETO dos aviões que passageiros NUNCA veem!")

    def test_3_hook_cover_text_derivation_and_opt_in_isolation(self):
        # Default desligado -> vazio
        p_off = VideoParams(video_subject="Por que os aviões NUNCA voam pelo Pacífico?")
        self.assertEqual(short_growth.resolve_hook_cover_text(p_off), "")

        # Ligado -> 2 a 4 palavras gigantes em CAIXA ALTA
        p_on = VideoParams(
            video_subject="O QUARTO SECRETO dos aviões que passageiros NUNCA veem!",
            short_growth_mode=True,
        )
        cover = short_growth.resolve_hook_cover_text(p_on)
        self.assertTrue(cover)
        self.assertEqual(cover, cover.upper())
        self.assertLessEqual(len(cover.split()), 4)
        self.assertIn("QUARTO", cover)

        # Texto explícito tem precedência e limita a 4 palavras
        p_exp = VideoParams(
            video_subject="Tema qualquer",
            hook_cover_text="200 toneladas no ar agora mesmo!",
        )
        self.assertEqual(short_growth.resolve_hook_cover_text(p_exp), "200 TONELADAS NO AR")

        # Quiz nunca recebe Frame-Capa automático
        p_quiz = VideoParams(
            video_subject="Quiz de geografia",
            video_format="quiz_paper",
            short_growth_mode=True,
        )
        self.assertEqual(short_growth.resolve_hook_cover_text(p_quiz), "")

    def test_4_autopilot_ideas_prompt_and_sanitization(self):
        prompt_off = autopilot.build_ideas_prompt(
            niche="curiosidades",
            count=5,
            language="pt-BR",
            short_growth_mode=False,
        )
        self.assertNotIn("Motor de Crescimento Shorts", prompt_off)

        prompt_on = autopilot.build_ideas_prompt(
            niche="curiosidades",
            count=5,
            language="pt-BR",
            short_growth_mode=True,
            target_duration_seconds=40,
            profile_id="default",
        )
        self.assertIn("Motor de Crescimento Shorts", prompt_on)
        self.assertIn("32s-48s", prompt_on)
        self.assertIn("QUARTO SECRETO", prompt_on)
        self.assertIn("YPP", prompt_on)

        fake_resp = (
            "1. Acender a luz gasta mais energia? A verdade revelada!\n"
            "2. O quarto secreto dos aviões comerciais\n"
        )
        with patch.object(llm, "_generate_response", return_value=fake_resp):
            ideas = autopilot.generate_ideas(
                niche="curiosidades",
                count=2,
                language="pt-BR",
                short_growth_mode=True,
                profile_id="default",
            )
        self.assertEqual(len(ideas), 2)
        self.assertNotIn("verdade revelada", ideas[0].lower())
        self.assertEqual(ideas[0], "Acender a luz gasta mais energia?")

    def test_5_llm_script_and_metadata_growth_mode(self):
        prompt_off = llm.build_script_prompt(
            video_subject="Como aviões voam?",
            language="pt-BR",
            short_growth_mode=False,
        )
        self.assertNotIn("Shorts Growth & YPP Contract", prompt_off)

        prompt_on = llm.build_script_prompt(
            video_subject="Como aviões voam?",
            language="pt-BR",
            short_growth_mode=True,
            target_duration_seconds=40,
            profile_id="default",
        )
        self.assertIn("Shorts Growth & YPP Contract (32-48s)", prompt_on)
        self.assertIn("85 e 125 palavras", prompt_on)
        self.assertIn("teto absoluto 52s", prompt_on)
        self.assertIn("YPP", prompt_on)

        # Metadados sociais: sanitiza clichê mesmo se o LLM insistir
        llm_json = (
            '{"title":"Acordar sonâmbulo mata? A verdade vai te chocar!",'
            '"caption":"Descubra o que acontece de verdade. Você já acordou alguém?",'
            '"hashtags":["#curiosidades","#ciencia","#shorts"]}'
        )
        with patch.object(llm, "_generate_response", return_value=llm_json):
            meta = llm.generate_social_metadata(
                video_subject="Acordar sonâmbulo mata?",
                video_script="Texto curto de teste.",
                language="pt-BR",
                platform="youtube_shorts",
                short_growth_mode=True,
                profile_id="default",
            )
        self.assertNotIn("vai te chocar", meta["title"].lower())
        self.assertEqual(meta["title"], "Acordar sonâmbulo mata?")

    def test_6_video_ass_hook_cover_only_when_enabled(self):
        srt_path = os.path.join(self._tmp.name, "sub.srt")
        Path(srt_path).write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nPrimeira legenda normal.\n",
            encoding="utf-8",
        )
        ass_off = os.path.join(self._tmp.name, "off.ass")
        params_off = VideoParams(
            video_subject="Por que aviões nunca voam pelo Pacífico?",
            video_aspect=VideoAspect.portrait,
            subtitle_enabled=True,
            short_growth_mode=False,
        )
        ok_off = video._convert_subtitles_to_ass(
            subtitle_path=srt_path,
            ass_path=ass_off,
            params=params_off,
            video_width=1080,
            video_height=1920,
            font_path="",
        )
        self.assertTrue(ok_off)
        content_off = Path(ass_off).read_text(encoding="utf-8")
        self.assertNotIn("HookCover", content_off)
        self.assertIn("Primeira legenda normal.", content_off)

        ass_on = os.path.join(self._tmp.name, "on.ass")
        params_on = VideoParams(
            video_subject="O QUARTO SECRETO dos aviões comerciais",
            video_aspect=VideoAspect.portrait,
            subtitle_enabled=True,
            short_growth_mode=True,
        )
        ok_on = video._convert_subtitles_to_ass(
            subtitle_path=srt_path,
            ass_path=ass_on,
            params=params_on,
            video_width=1080,
            video_height=1920,
            font_path="",
        )
        self.assertTrue(ok_on)
        content_on = Path(ass_on).read_text(encoding="utf-8")
        self.assertIn("Style: HookCover,", content_on)
        self.assertIn("&H0000E6FF&", content_on)
        self.assertIn("Dialogue: 1,0:00:00.00,0:00:01.60,HookCover,,0,0,0,,", content_on)
        self.assertIn("QUARTO", content_on)
        self.assertIn("Primeira legenda normal.", content_on)

    def test_7_editorial_settings_persistence_validation_and_quiz_guard(self):
        # Default desligado
        s0 = profile_manager.get_profile_settings("default", db_path=self.db_path)
        self.assertFalse(s0.editorial.short_growth_mode)
        self.assertIsNone(s0.editorial.target_duration_seconds)
        self.assertIsNone(s0.editorial.outliers_file)

        # Preserva topic_brief e web_search ao ligar short_growth_mode
        s0.editorial.topic_brief = "Curiosidades curtas"
        s0.editorial.web_search = True
        with patch.object(operator_console, "require_primary_instance", return_value=None):
            profile_manager.update_profile_settings("default", s0, db_path=self.db_path)
            updated = profile_manager.update_profile_editorial_settings(
                "default",
                {
                    "short_growth_mode": True,
                    "target_duration_seconds": 40,
                    "outliers_file": "docs/growth/outliers_dose_diaria_internet.json",
                },
                db_path=self.db_path,
            )
            self.assertTrue(updated.short_growth_mode)
            self.assertEqual(updated.target_duration_seconds, 40)
            self.assertEqual(updated.outliers_file, "docs/growth/outliers_dose_diaria_internet.json")
            self.assertEqual(updated.topic_brief, "Curiosidades curtas")
            self.assertTrue(updated.web_search)

            # Duração fora da faixa -> ValueError
            with self.assertRaises(ValueError):
                profile_manager.update_profile_editorial_settings(
                    "default",
                    {"target_duration_seconds": 10},
                    db_path=self.db_path,
                )

            # Bloqueio em canal Quiz
            quiz_prof = profile_manager.create_profile(
                name="Canal Quiz Teste",
                niche="quiz",
                db_path=self.db_path,
            )
            quiz_settings = profile_manager.get_profile_settings(quiz_prof["id"], db_path=self.db_path)
            quiz_settings.editorial.video_format = "quiz_paper"
            profile_manager.update_profile_settings(quiz_prof["id"], quiz_settings, db_path=self.db_path)
            with self.assertRaises(ValueError):
                profile_manager.update_profile_editorial_settings(
                    quiz_prof["id"],
                    {"short_growth_mode": True},
                    db_path=self.db_path,
                )

        ctx = profile_manager.get_generation_profile_context("default", db_path=self.db_path)
        self.assertTrue(ctx["short_growth_mode"])
        self.assertEqual(ctx["target_duration_seconds"], 40)
        self.assertEqual(ctx["outliers_file"], "docs/growth/outliers_dose_diaria_internet.json")

    def test_8_post_for_me_optional_category_and_language_backwards_compatible(self):
        client = post_for_me.PostForMeClient(api_key="test-key")
        captured = []

        def _fake_request(method, path, json_data=None, **kwargs):
            captured.append(json_data)
            return {"data": {"id": "post_1"}}

        with patch.object(client, "_request", side_effect=_fake_request):
            client.create_social_post(
                caption="Descrição",
                social_account_id="acc_1",
                media_url="https://example.com/v.mp4",
                title="Título curto",
                privacy_status="public",
                external_id="ext_1",
            )
            yt_default = captured[-1]["platform_configurations"]["youtube"]
            self.assertNotIn("category_id", yt_default)
            self.assertNotIn("default_language", yt_default)

            client.create_social_post(
                caption="Descrição",
                social_account_id="acc_1",
                media_url="https://example.com/v.mp4",
                title="Título curto",
                privacy_status="public",
                external_id="ext_2",
                category_id="27",
                default_language="pt-BR",
            )
            yt_growth = captured[-1]["platform_configurations"]["youtube"]
            self.assertEqual(yt_growth["category_id"], "27")
            self.assertEqual(yt_growth["default_language"], "pt-BR")

    def test_9_visual_director_prompt_injects_3d_popout_scene1_only_when_enabled(self):
        from app.services import visual_director

        scenes = [
            {
                "scene_index": 1,
                "narration": "Um avião de 200 toneladas consegue decolar por causa deste segredo.",
                "current_visual_intent": "cinematic aircraft takeoff",
                "current_search_terms": ["airplane turbine"],
            }
        ]
        prompt_off = visual_director.build_director_prompt(
            normalized_scenes=scenes,
            video_subject="Como um avião de 200 toneladas voa?",
            niche="curiosidades",
            visual_style_brief="cinematic",
            short_growth_mode=False,
        )
        self.assertNotIn("THUMB-STOPPER SCENE 1", prompt_off)
        self.assertNotIn("coming out of the screen", prompt_off)

        prompt_on = visual_director.build_director_prompt(
            normalized_scenes=scenes,
            video_subject="Como um avião de 200 toneladas voa?",
            niche="curiosidades",
            visual_style_brief="cinematic",
            short_growth_mode=True,
        )
        self.assertIn("THUMB-STOPPER SCENE 1", prompt_on)
        self.assertIn("coming out of the screen", prompt_on)
        self.assertIn("55-65+", prompt_on)
        self.assertIn("NO bikinis", prompt_on)
        self.assertIn("pop-out", prompt_on)

    def test_10_video_ass_hook_cover_uses_reinforced_thumb_styling(self):
        srt_path = os.path.join(self._tmp.name, "sub_thumb.srt")
        Path(srt_path).write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nLegenda normal.\n",
            encoding="utf-8",
        )
        ass_path = os.path.join(self._tmp.name, "thumb.ass")
        params_on = VideoParams(
            video_subject="Como um avião de 200 toneladas voa?",
            video_aspect=VideoAspect.portrait,
            subtitle_enabled=True,
            short_growth_mode=True,
        )
        ok = video._convert_subtitles_to_ass(
            subtitle_path=srt_path,
            ass_path=ass_path,
            params=params_on,
            video_width=1080,
            video_height=1920,
            font_path="",
        )
        self.assertTrue(ok)
        content = Path(ass_path).read_text(encoding="utf-8")
        # Em 1920p: font_size = int(1920 * 0.062) = 119, Outline >= 10, Shadow = 4
        self.assertIn("Style: HookCover,", content)
        self.assertIn(",119,&H0000E6FF&,", content)
        self.assertIn(",1,10,4,8,", content)

    def test_11_script_prompt_suppresses_cross_platform_60s_when_short_growth_enabled(self):
        prompt_off = llm.build_script_prompt(
            video_subject="Como um avião de 200 toneladas voa?",
            language="pt-BR",
            monetization_preset="cross_platform",
            short_growth_mode=False,
        )
        self.assertIn("62", prompt_off)
        self.assertIn("140", prompt_off)

        prompt_on = llm.build_script_prompt(
            video_subject="Como um avião de 200 toneladas voa?",
            language="pt-BR",
            monetization_preset="cross_platform",
            short_growth_mode=True,
            target_duration_seconds=40,
            profile_id="default",
        )
        self.assertNotIn("62 a 75", prompt_on)
        self.assertNotIn("62–75", prompt_on)
        self.assertNotIn("140", prompt_on)
        self.assertIn("32 a 48 segundos", prompt_on)
        self.assertIn("85 e 125 palavras", prompt_on)
        # Mantém diretrizes gerais de naturalidade e rigor factual
        self.assertIn("NÃO invente fatos", prompt_on)

    def test_12_escolhas_outliers_and_unique_title_from_dilemma1(self):
        data = short_growth.load_channel_outliers(profile_id="profile-4d18bf9a5d94")
        self.assertIsNotNone(data)
        self.assertEqual(data.get("channel"), "Dose Diária de Escolhas")
        self.assertEqual(len(data.get("outliers", [])), 10)

        dilemmas = [
            {
                "id": "q1",
                "top": {"title": "CASA PRÓPRIA QUITADA"},
                "bottom": {"title": "VIAJAR O MUNDO GRÁTIS"},
            }
        ]
        # Título sempre espelha o Dilema #1 mesmo quando fallback_title traz tema/dilema diferente
        title = short_growth.build_quiz_dilemma_unique_title(
            dilemmas,
            fallback_title="Visitar o passado histórico ou colonizar Marte agora? 🤯",
        )
        self.assertIn("Casa Própria Quitada", title)
        self.assertIn("Viajar o Mundo Grátis", title)
        self.assertNotIn("Marte", title)
        self.assertTrue(title.endswith("?") or title.endswith("🤯"))
        self.assertLessEqual(len(title), 58)

        # Duração e contagem de dilemas para alvo 40s
        bounds = short_growth.resolve_quiz_dilemma_duration_bounds(40)
        self.assertEqual((bounds["render_min"], bounds["render_max"]), (30.0, 48.0))
        self.assertEqual((bounds["safety_min"], bounds["safety_max"]), (28.0, 52.0))
        self.assertEqual(short_growth.resolve_quiz_dilemma_question_count(40), 5)
        self.assertEqual(short_growth.resolve_quiz_dilemma_question_count(32), 4)

    def test_13_quiz_dilemma_allows_short_growth_while_quiz_paper_stays_blocked(self):
        with patch.object(operator_console, "require_primary_instance", return_value=None):
            dilemma_prof = profile_manager.create_profile(
                name="Dose Diária de Escolhas Teste",
                niche="escolhas",
                db_path=self.db_path,
            )
            d_settings = profile_manager.get_profile_settings(dilemma_prof["id"], db_path=self.db_path)
            d_settings.editorial.video_format = "quiz_dilemma"
            profile_manager.update_profile_settings(dilemma_prof["id"], d_settings, db_path=self.db_path)

            updated = profile_manager.update_profile_editorial_settings(
                dilemma_prof["id"],
                {
                    "short_growth_mode": True,
                    "target_duration_seconds": 40,
                    "outliers_file": "docs/growth/outliers_dose_diaria_escolhas.json",
                    "topic_brief": "Quiz rápido 30-48s para público 25-44 anos.",
                },
                db_path=self.db_path,
            )
            self.assertTrue(updated.short_growth_mode)
            self.assertEqual(updated.target_duration_seconds, 40)
            self.assertEqual(updated.topic_brief, "Quiz rápido 30-48s para público 25-44 anos.")

            # web_search continua proibido para quiz_dilemma
            with self.assertRaises(ValueError):
                profile_manager.update_profile_editorial_settings(
                    dilemma_prof["id"],
                    {"web_search": True},
                    db_path=self.db_path,
                )

        ctx = profile_manager.get_generation_profile_context(dilemma_prof["id"], db_path=self.db_path)
        self.assertTrue(ctx["short_growth_mode"])
        self.assertEqual(ctx["target_duration_seconds"], 40)

    def test_14_quiz_safety_gate_duration_passes_short_window_only_when_enabled(self):
        from app.services import quiz_safety_gate
        from app.models import const

        # Legado (short_growth_mode=False): 39.5s fica em REVIEW
        res_legacy = quiz_safety_gate.evaluate_quiz_duration_safety(
            task_id="task-quiz-legacy-39s",
            actual_duration=39.5,
            platform="youtube",
            short_growth_mode=False,
            db_path=self.db_path,
        )
        self.assertEqual(res_legacy["safety_status"], const.SAFETY_STATUS_REVIEW)

        # Opt-in (short_growth_mode=True, target=40s): 39.5s é PASS
        res_short = quiz_safety_gate.evaluate_quiz_duration_safety(
            task_id="task-quiz-short-39s",
            actual_duration=39.5,
            platform="youtube",
            short_growth_mode=True,
            target_duration_seconds=40,
            db_path=self.db_path,
        )
        self.assertEqual(res_short["safety_status"], const.SAFETY_STATUS_PASS)

        # Opt-in mas abaixo de 15s continua BLOCK
        res_too_short = quiz_safety_gate.evaluate_quiz_duration_safety(
            task_id="task-quiz-short-12s",
            actual_duration=12.0,
            platform="youtube",
            short_growth_mode=True,
            target_duration_seconds=40,
            db_path=self.db_path,
        )
        self.assertEqual(res_too_short["safety_status"], const.SAFETY_STATUS_BLOCK)

    def test_15_quiz_engine_pause_plan_centers_on_short_window_and_preserves_legacy_65s(self):
        from scripts.poc_quiz_render import QuizConfig, QuizEngine

        voice_5 = [
            {"dur_voice": 4.2, "is_hook": True, "dur_hook": 2.4},
            {"dur_voice": 4.0, "is_hook": False, "dur_hook": 0.0},
            {"dur_voice": 4.0, "is_hook": False, "dur_hook": 0.0},
            {"dur_voice": 4.1, "is_hook": False, "dur_hook": 0.0},
            {"dur_voice": 4.2, "is_hook": False, "dur_hook": 0.0},
        ]
        cfg_short = QuizConfig(
            output_video_path=os.path.join(self._tmp.name, "short.mp4"),
            output_thumbnail_path=os.path.join(self._tmp.name, "short.jpg"),
            temp_dir=os.path.join(self._tmp.name, "tmp_short"),
            images_dir=os.path.join(self._tmp.name, "img_short"),
            min_target_duration_sec=30.0,
            target_duration_range=(30.0, 48.0),
            short_growth_mode=True,
        )
        plan_short = QuizEngine(cfg_short).calculate_pause_plan(voice_5)
        self.assertGreaterEqual(plan_short["total_duration"], 30.0)
        self.assertLessEqual(plan_short["total_duration"], 48.0)
        self.assertAlmostEqual(plan_short["total_duration"], 39.0, delta=0.5)

        cfg_legacy = QuizConfig(
            output_video_path=os.path.join(self._tmp.name, "legacy.mp4"),
            output_thumbnail_path=os.path.join(self._tmp.name, "legacy.jpg"),
            temp_dir=os.path.join(self._tmp.name, "tmp_legacy"),
            images_dir=os.path.join(self._tmp.name, "img_legacy"),
            min_target_duration_sec=60.0,
            target_duration_range=(60.0, 70.0),
            short_growth_mode=False,
        )
        plan_legacy = QuizEngine(cfg_legacy).calculate_pause_plan(voice_5)
        self.assertAlmostEqual(plan_legacy["total_duration"], 65.0, delta=0.5)

    def test_16_quiz_generator_and_assets_short_growth_prompt_and_pop_out_3d(self):
        import io
        from PIL import Image
        from app.services.quiz_generator import QuizContentGenerator
        from app.services.quiz_assets import QuizAssetManager

        gen = QuizContentGenerator()
        prompt_on = gen._build_generation_prompt(
            niche="escolhas",
            format_type="subjective",
            num_questions=4,
            quiz_title=None,
            closing_type="engagement_cta",
            short_growth_mode=True,
            target_duration_seconds=40,
            outliers_file="docs/growth/outliers_dose_diaria_escolhas.json",
        )
        self.assertIn("MODO SHORTS CURTOS", prompt_on)
        self.assertIn("59.5% Feminino", prompt_on)
        self.assertIn("ZERO temas sexuais/+18", prompt_on)
        self.assertIn("TÍTULO ÚNICO OBRIGATÓRIO", prompt_on)
        self.assertIn("2 a 4 palavras concretas", prompt_on)

        # Cascata de query concreta remove ruído 3D/lighting que falha no Pexels
        cascade = QuizAssetManager._build_fallback_search_queries(
            "3d render dramatic vibrant luxury beach house glowing studio lighting"
        )
        self.assertTrue(len(cascade) >= 2)
        self.assertEqual(cascade[0], "luxury beach house")
        self.assertNotIn("3d", cascade[0].lower())
        self.assertNotIn("lighting", cascade[0].lower())

        # pop_out_3d em QuizAssetManager.prepare_image funciona sem erro e preserva resolução
        buf = io.BytesIO()
        Image.new("RGB", (800, 600), (180, 60, 40)).save(buf, format="JPEG")
        img_out = QuizAssetManager.prepare_image(buf.getvalue(), pop_out_3d=True)
        self.assertEqual(img_out.size, QuizAssetManager.TARGET_RESOLUTION)


if __name__ == "__main__":
    unittest.main()
