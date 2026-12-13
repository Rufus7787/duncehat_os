
## Session 2026-12-12 21:54 (program #2)

### tuned sample on D4 to -24
```
  +0x1928  pad D04 layer 1 +0x14 (tuning? (s16, lo))   [pad +0x14]     00 00 -> a0 f6   (16-bit signed 0 -> -2400)
```

### changed sample level from 100 to 15
```
  +0x1739  pad D01 layer 1 +0x11 (level?)   [pad +0x11]                100 ->  15   (0x64 -> 0x0F, signed 100 -> 15)
```

### set filter from 100 to 15 and resonance from 0 to 80
```
  +0x18E2  pad D03 +0x72 (filter 1 res?)                               64 00 -> 0f 50   (16-bit signed 100 -> 20495)
```

### attack to 90
```
  +0x1E9A  pad D12 +0x66 (decay?)                                        0 ->  90   (0x00 -> 0x5A, signed 0 -> 90)
```

### decay to 90
```
  +0x1E9B  pad D12 +0x67 (decay mode?)                                   5 ->  90   (0x05 -> 0x5A, signed 5 -> 90)
```

### velocity to 10
```
  +0x1E9F  pad D12 +0x6B (?)                                           100 ->  10   (0x64 -> 0x0A, signed 100 -> 10)
```

### nothing
```
  (no change)
```

## Session 2026-12-12 22:13 (program #2)

### renamed DJ-Hip_Set To PJ-Hip_Set
```
  +0x0004  header +0x04                                                 68 ->  80   (0x44 -> 0x50, signed 68 -> 80)
```

### mute group set to 10
```
  +0x04F7  pad A08 +0x63 (mute group?)                                   0 ->  10   (0x00 -> 0x0A, signed 0 -> 10)
```

### switched Pad from Poly to Mono
```
  +0x059A  pad A09 +0x62 (voice overlap?)                                0 ->   1   (0x00 -> 0x01, signed 0 -> 1)
```

### decay mode start
```
  +0x05A0  pad A09 +0x68 (decay mode?)                                   0 ->   1   (0x00 -> 0x01, signed 0 -> 1)
```

### switched from lowpass to highpass filter
```
  +0x05A9  pad A09 +0x71 (filter type?)                                  1 ->   3   (0x01 -> 0x03, signed 1 -> 3)
```

### switched from one shot to note on
```
  +0x0176  pad A03 layer 1 +0x16 (play mode? (one shot / note on))   [pad +0x16]    0 ->   1   (0x00 -> 0x01, signed 0 -> 1)
```

### tuned to -24 on layer 2
```
  +0x0030  pad A01 layer 2 +0x00 (sample name)   [pad +0x18]             0 ->  67   (0x00 -> 0x43, signed 0 -> 67)
  +0x0031  pad A01 layer 2 +0x01 (sample name)   [pad +0x19]             0 -> 108   (0x00 -> 0x6C, signed 0 -> 108)
  +0x0032  pad A01 layer 2 +0x02 (sample name)   [pad +0x1A]             0 ->  97   (0x00 -> 0x61, signed 0 -> 97)
  +0x0033  pad A01 layer 2 +0x03 (sample name)   [pad +0x1B]             0 -> 112   (0x00 -> 0x70, signed 0 -> 112)
  +0x0034  pad A01 layer 2 +0x04 (sample name)   [pad +0x1C]             0 ->  56   (0x00 -> 0x38, signed 0 -> 56)
  +0x0035  pad A01 layer 2 +0x05 (sample name)   [pad +0x1D]             0 ->  48   (0x00 -> 0x30, signed 0 -> 48)
  +0x0036  pad A01 layer 2 +0x06 (sample name)   [pad +0x1E]             0 ->  56   (0x00 -> 0x38, signed 0 -> 56)
  +0x0037  pad A01 layer 2 +0x07 (sample name)   [pad +0x1F]             0 ->  51   (0x00 -> 0x33, signed 0 -> 51)
  +0x0038  pad A01 layer 2 +0x08 (sample name)   [pad +0x20]             0 ->  48   (0x00 -> 0x30, signed 0 -> 48)
  +0x003B  pad A01 layer 2 +0x0B (sample name)   [pad +0x23]             0 ->  49   (0x00 -> 0x31, signed 0 -> 49)
  +0x0178  pad A03 layer 2 +0x00 (sample name)   [pad +0x18]             0 ->  48   (0x00 -> 0x30, signed 0 -> 48)
  +0x0179  pad A03 layer 2 +0x01 (sample name)   [pad +0x19]             0 ->  50   (0x00 -> 0x32, signed 0 -> 50)
  +0x017A  pad A03 layer 2 +0x02 (sample name)   [pad +0x1A]             0 ->  67   (0x00 -> 0x43, signed 0 -> 67)
  +0x017B  pad A03 layer 2 +0x03 (sample name)   [pad +0x1B]             0 -> 108   (0x00 -> 0x6C, signed 0 -> 108)
  +0x017C  pad A03 layer 2 +0x04 (sample name)   [pad +0x1C]             0 ->  97   (0x00 -> 0x61, signed 0 -> 97)
  +0x017D  pad A03 layer 2 +0x05 (sample name)   [pad +0x1D]             0 -> 112   (0x00 -> 0x70, signed 0 -> 112)
  +0x017E  pad A03 layer 2 +0x06 (sample name)   [pad +0x1E]             0 ->  49   (0x00 -> 0x31, signed 0 -> 49)
  +0x017F  pad A03 layer 2 +0x07 (sample name)   [pad +0x1F]             0 ->  76   (0x00 -> 0x4C, signed 0 -> 76)
  +0x0180  pad A03 layer 2 +0x08 (sample name)   [pad +0x20]             0 -> 105   (0x00 -> 0x69, signed 0 -> 105)
  +0x0181  pad A03 layer 2 +0x09 (sample name)   [pad +0x21]             0 -> 110   (0x00 -> 0x6E, signed 0 -> 110)
  +0x018C  pad A03 layer 2 +0x14 (tune (s16, cents: -2400 = -24 semitones) !)   [pad +0x2C]  00 00 -> a0 f6   (16-bit signed 0 -> -2400)
```

### changed pad A8 from g# to eflat
```
  +0x1EDF  pad->note table, pad A08                                     44 ->  39   (0x2C -> 0x27, signed 44 -> 39)
  +0x1F2F  note->pad table, note 39                                     31 ->   7   (0x1F -> 0x07, signed 31 -> 7)
  +0x1F34  note->pad table, note 44                                      7 ->  48   (0x07 -> 0x30, signed 7 -> 48)
```

### note repeat
```
  (no change)
```

## Session 2026-12-12 22:38 (program #2)

### hard pan to left
```
  +0x03DC  pad A06 +0x90 (?)                                            50 ->   0   (0x32 -> 0x00, signed 50 -> 0)
```

### rolled back to mid
```
  +0x03DC  pad A06 +0x90 (?)                                             0 ->  50   (0x00 -> 0x32, signed 0 -> 50)
```
