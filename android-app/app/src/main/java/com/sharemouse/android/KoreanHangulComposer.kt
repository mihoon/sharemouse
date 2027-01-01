package com.sharemouse.android

/**
 * Standard Korean 2-set (두벌식) Hangul syllable composer for PC QWERTY keyboard input.
 * Produces incremental (committed, composing) pairs suitable for Android InputConnection
 * or AccessibilityNodeInfo text updates.
 */
class KoreanHangulComposer {

    data class Result(
        val committed: String = "",
        val composing: String = ""
    )

    private var cho: Int = -1
    private var jung: Int = -1
    private var jong: Int = 0

    val hasComposing: Boolean
        get() = cho != -1 || jung != -1

    fun currentComposing(): String {
        if (cho != -1 && jung != -1) {
            return (0xAC00 + (cho * 21 + jung) * 28 + jong).toChar().toString()
        }
        if (cho != -1) {
            return CHO_COMPAT[cho].toString()
        }
        if (jung != -1) {
            return JUNG_COMPAT[jung].toString()
        }
        return ""
    }

    fun flush(): String {
        val text = currentComposing()
        reset()
        return text
    }

    fun reset() {
        cho = -1
        jung = -1
        jong = 0
    }

    /**
     * Handle Backspace while composing. Returns true if a jamo was deleted from
     * the active composing buffer (caller should update composing text instead of
     * sending a regular Backspace).
     */
    fun backspace(): Boolean {
        if (!hasComposing) return false

        if (jong != 0) {
            val split = COMPOUND_JONG_SPLIT[jong]
            jong = split?.first ?: 0
            return true
        }
        if (jung != -1) {
            val split = COMPOUND_JUNG_SPLIT[jung]
            if (split != null) {
                jung = split.first
            } else {
                jung = -1
            }
            return true
        }
        if (cho != -1) {
            cho = -1
            return true
        }
        return false
    }

    /**
     * Feed a single ASCII character from a QWERTY keyboard in Korean mode.
     * Returns null if the character is not a Korean jamo key (caller should flush + emit ch).
     */
    fun inputQwertyChar(ch: Char): Result? {
        val jamo = QWERTY_TO_JAMO[ch] ?: return null
        val cIdx = CHO_COMPAT.indexOf(jamo)
        val vIdx = JUNG_COMPAT.indexOf(jamo)

        return if (cIdx != -1) {
            handleConsonant(cIdx)
        } else if (vIdx != -1) {
            handleVowel(vIdx)
        } else {
            null
        }
    }

    private fun handleConsonant(cIdx: Int): Result {
        // Case 1: Empty buffer -> start initial consonant
        if (cho == -1 && jung == -1) {
            cho = cIdx
            return Result(composing = currentComposing())
        }

        // Case 2: Only initial consonant (or only vowel) -> commit previous, start new initial
        if (jung == -1 || cho == -1) {
            val committed = flush()
            cho = cIdx
            return Result(committed = committed, composing = currentComposing())
        }

        // Case 3: Have cho + jung, no jong yet -> try to place as final consonant
        if (jong == 0) {
            val jIdx = CHO_TO_JONG[cIdx]
            if (jIdx != 0) {
                jong = jIdx
                return Result(composing = currentComposing())
            }
            // Consonant cannot be a final (ㄸ, ㅃ, ㅉ) -> commit and start new syllable
            val committed = flush()
            cho = cIdx
            return Result(committed = committed, composing = currentComposing())
        }

        // Case 4: Have cho + jung + jong -> try compound final consonant
        val secondJong = CHO_TO_JONG[cIdx]
        val combined = if (secondJong != 0) COMPOUND_JONG[Pair(jong, secondJong)] else null
        if (combined != null) {
            jong = combined
            return Result(composing = currentComposing())
        }

        // Otherwise commit current syllable and start new one with cIdx
        val committed = flush()
        cho = cIdx
        return Result(committed = committed, composing = currentComposing())
    }

    private fun handleVowel(vIdx: Int): Result {
        // Case 1: Empty buffer -> standalone vowel
        if (cho == -1 && jung == -1) {
            jung = vIdx
            return Result(composing = currentComposing())
        }

        // Case 2: Have cho only -> attach vowel
        if (cho != -1 && jung == -1) {
            jung = vIdx
            return Result(composing = currentComposing())
        }

        // Case 3: Standalone vowel (no cho) -> try compound vowel or commit
        if (cho == -1 && jung != -1) {
            val combined = COMPOUND_JUNG[Pair(jung, vIdx)]
            if (combined != null) {
                jung = combined
                return Result(composing = currentComposing())
            }
            val committed = flush()
            jung = vIdx
            return Result(committed = committed, composing = currentComposing())
        }

        // Case 4: Have cho + jung, no jong -> try compound vowel
        if (jong == 0) {
            val combined = COMPOUND_JUNG[Pair(jung, vIdx)]
            if (combined != null) {
                jung = combined
                return Result(composing = currentComposing())
            }
            val committed = flush()
            jung = vIdx
            return Result(committed = committed, composing = currentComposing())
        }

        // Case 5: Have cho + jung + jong -> move (last part of) jong to next syllable's cho
        val split = COMPOUND_JONG_SPLIT[jong]
        val nextCho: Int
        if (split != null) {
            jong = split.first
            nextCho = JONG_TO_CHO[split.second] ?: 0
        } else {
            nextCho = JONG_TO_CHO[jong] ?: 0
            jong = 0
        }
        val committed = flush()
        cho = nextCho
        jung = vIdx
        return Result(committed = committed, composing = currentComposing())
    }

    companion object {
        private val CHO_COMPAT = charArrayOf(
            'ㄱ', 'ㄲ', 'ㄴ', 'ㄷ', 'ㄸ', 'ㄹ', 'ㅁ', 'ㅂ', 'ㅃ',
            'ㅅ', 'ㅆ', 'ㅇ', 'ㅈ', 'ㅉ', 'ㅊ', 'ㅋ', 'ㅌ', 'ㅍ', 'ㅎ'
        )

        private val JUNG_COMPAT = charArrayOf(
            'ㅏ', 'ㅐ', 'ㅑ', 'ㅒ', 'ㅓ', 'ㅔ', 'ㅕ', 'ㅖ', 'ㅗ', 'ㅘ', 'ㅙ',
            'ㅚ', 'ㅛ', 'ㅜ', 'ㅝ', 'ㅞ', 'ㅟ', 'ㅠ', 'ㅡ', 'ㅢ', 'ㅣ'
        )

        // Maps cho index (0..18) -> jong index (1..27), or 0 if not allowed as final
        private val CHO_TO_JONG = intArrayOf(
            1, 2, 4, 7, 0, 8, 16, 17, 0,
            19, 20, 21, 22, 0, 23, 24, 25, 26, 27
        )

        // Maps single jong index -> cho index
        private val JONG_TO_CHO = mapOf(
            1 to 0, 2 to 1, 4 to 2, 7 to 3, 8 to 5,
            16 to 6, 17 to 7, 19 to 9, 20 to 10, 21 to 11,
            22 to 12, 23 to 14, 24 to 15, 25 to 16, 26 to 17, 27 to 18
        )

        private val COMPOUND_JUNG = mapOf(
            Pair(8, 0) to 9,   // ㅗ + ㅏ = ㅘ
            Pair(8, 1) to 10,  // ㅗ + ㅐ = ㅙ
            Pair(8, 20) to 11, // ㅗ + ㅣ = ㅚ
            Pair(13, 4) to 14, // ㅜ + ㅓ = ㅝ
            Pair(13, 5) to 15, // ㅜ + ㅔ = ㅞ
            Pair(13, 20) to 16,// ㅜ + ㅣ = ㅟ
            Pair(18, 20) to 19 // ㅡ + ㅣ = ㅢ
        )

        private val COMPOUND_JUNG_SPLIT = COMPOUND_JUNG.entries.associate { it.value to it.key }

        private val COMPOUND_JONG = mapOf(
            Pair(1, 19) to 3,  // ㄱ + ㅅ = ㄳ
            Pair(4, 22) to 5,  // ㄴ + ㅈ = ㄵ
            Pair(4, 27) to 6,  // ㄴ + ㅎ = ㄶ
            Pair(8, 1) to 9,   // ㄹ + ㄱ = ㄺ
            Pair(8, 16) to 10, // ㄹ + ㅁ = ㄻ
            Pair(8, 17) to 11, // ㄹ + ㅂ = ㄼ
            Pair(8, 19) to 12, // ㄹ + ㅅ = ㄽ
            Pair(8, 25) to 13, // ㄹ + ㅌ = ㄾ
            Pair(8, 26) to 14, // ㄹ + ㅍ = ㄿ
            Pair(8, 27) to 15, // ㄹ + ㅎ = ㅀ
            Pair(17, 19) to 18 // ㅂ + ㅅ = ㅄ
        )

        private val COMPOUND_JONG_SPLIT = COMPOUND_JONG.entries.associate { it.value to it.key }

        private val QWERTY_TO_JAMO = mapOf(
            'q' to 'ㅂ', 'Q' to 'ㅃ',
            'w' to 'ㅈ', 'W' to 'ㅉ',
            'e' to 'ㄷ', 'E' to 'ㄸ',
            'r' to 'ㄱ', 'R' to 'ㄲ',
            't' to 'ㅅ', 'T' to 'ㅆ',
            'y' to 'ㅛ', 'Y' to 'ㅛ',
            'u' to 'ㅕ', 'U' to 'ㅕ',
            'i' to 'ㅑ', 'I' to 'ㅑ',
            'o' to 'ㅐ', 'O' to 'ㅒ',
            'p' to 'ㅔ', 'P' to 'ㅖ',
            'a' to 'ㅁ', 'A' to 'ㅁ',
            's' to 'ㄴ', 'S' to 'ㄴ',
            'd' to 'ㅇ', 'D' to 'ㅇ',
            'f' to 'ㄹ', 'F' to 'ㄹ',
            'g' to 'ㅎ', 'G' to 'ㅎ',
            'h' to 'ㅗ', 'H' to 'ㅗ',
            'j' to 'ㅓ', 'J' to 'ㅓ',
            'k' to 'ㅏ', 'K' to 'ㅏ',
            'l' to 'ㅣ', 'L' to 'ㅣ',
            'z' to 'ㅋ', 'Z' to 'ㅋ',
            'x' to 'ㅌ', 'X' to 'ㅌ',
            'c' to 'ㅊ', 'C' to 'ㅊ',
            'v' to 'ㅍ', 'V' to 'ㅍ',
            'b' to 'ㅠ', 'B' to 'ㅠ',
            'n' to 'ㅜ', 'N' to 'ㅜ',
            'm' to 'ㅡ', 'M' to 'ㅡ'
        )
    }
}
