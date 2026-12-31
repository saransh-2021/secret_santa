const FIELD_EXP = new Uint8Array(512)
const FIELD_LOG = new Uint8Array(256)
let fieldValue = 1
for (let index = 0; index < 255; index += 1) {
  FIELD_EXP[index] = fieldValue
  FIELD_LOG[fieldValue] = index
  fieldValue <<= 1
  if (fieldValue & 0x100) fieldValue ^= 0x11d
}
for (let index = 255; index < FIELD_EXP.length; index += 1) {
  FIELD_EXP[index] = FIELD_EXP[index - 255]
}

const versions = [
  { data: 19, error: 7, blocks: 1, alignment: [] },
  { data: 34, error: 10, blocks: 1, alignment: [6, 18] },
  { data: 55, error: 15, blocks: 1, alignment: [6, 22] },
  { data: 80, error: 20, blocks: 1, alignment: [6, 26] },
  { data: 108, error: 26, blocks: 1, alignment: [6, 30] },
  { data: 136, error: 18, blocks: 2, alignment: [6, 34] },
  { data: 156, error: 20, blocks: 2, alignment: [6, 22, 38] },
  { data: 194, error: 24, blocks: 2, alignment: [6, 24, 42] },
  { data: 232, error: 30, blocks: 2, alignment: [6, 26, 46] },
]

function multiply(left, right) {
  return left && right ? FIELD_EXP[FIELD_LOG[left] + FIELD_LOG[right]] : 0
}

function polynomial(degree) {
  let result = [1]
  for (let index = 0; index < degree; index += 1) {
    const next = Array(result.length + 1).fill(0)
    const root = FIELD_EXP[index]
    result.forEach((coefficient, offset) => {
      next[offset] ^= coefficient
      next[offset + 1] ^= multiply(coefficient, root)
    })
    result = next
  }
  return result
}

function errorCorrection(data, degree) {
  const generator = polynomial(degree)
  const result = [...data, ...Array(degree).fill(0)]
  data.forEach((_, offset) => {
    const factor = result[offset]
    if (!factor) return
    generator.forEach((coefficient, inner) => {
      result[offset + inner] ^= multiply(coefficient, factor)
    })
  })
  return result.slice(data.length)
}

function appendBits(bits, value, count) {
  for (let offset = count - 1; offset >= 0; offset -= 1) bits.push((value >>> offset) & 1)
}

function codewords(bytes, version) {
  const bits = []
  appendBits(bits, 0b0100, 4)
  appendBits(bits, bytes.length, 8)
  bytes.forEach((value) => appendBits(bits, value, 8))
  appendBits(bits, 0, Math.min(4, version.data * 8 - bits.length))
  while (bits.length % 8) bits.push(0)
  const data = []
  for (let offset = 0; offset < bits.length; offset += 8) {
    data.push(bits.slice(offset, offset + 8).reduce((value, bit) => (value << 1) | bit, 0))
  }
  for (let pad = 0; data.length < version.data; pad += 1) {
    data.push(pad % 2 ? 0x11 : 0xec)
  }
  const blockSize = version.data / version.blocks
  const blocks = Array.from({ length: version.blocks }, (_, index) =>
    data.slice(index * blockSize, (index + 1) * blockSize),
  )
  const errors = blocks.map((block) => errorCorrection(block, version.error))
  const result = []
  for (let offset = 0; offset < blockSize; offset += 1) {
    blocks.forEach((block) => result.push(block[offset]))
  }
  for (let offset = 0; offset < version.error; offset += 1) {
    errors.forEach((block) => result.push(block[offset]))
  }
  return result
}

function bchRemainder(value, degree, divisor) {
  let remainder = value << degree
  while (Math.floor(Math.log2(remainder)) >= degree) {
    remainder ^= divisor << (Math.floor(Math.log2(remainder)) - degree)
  }
  return remainder
}

function maskAt(mask, row, column) {
  if (mask === 0) return (row + column) % 2 === 0
  if (mask === 1) return row % 2 === 0
  if (mask === 2) return column % 3 === 0
  if (mask === 3) return (row + column) % 3 === 0
  if (mask === 4) return (Math.floor(row / 2) + Math.floor(column / 3)) % 2 === 0
  if (mask === 5) return ((row * column) % 2) + ((row * column) % 3) === 0
  if (mask === 6) return (((row * column) % 2) + ((row * column) % 3)) % 2 === 0
  return (((row + column) % 2) + ((row * column) % 3)) % 2 === 0
}

function drawFormat(matrix, reserved, size, mask) {
  const data = (0b01 << 3) | mask
  const bits = ((data << 10) | bchRemainder(data, 10, 0x537)) ^ 0x5412
  const set = (row, column, offset) => {
    matrix[row][column] = ((bits >>> offset) & 1) === 1
    reserved[row][column] = true
  }
  for (let index = 0; index <= 5; index += 1) set(8, index, index)
  set(8, 7, 6)
  set(8, 8, 7)
  set(7, 8, 8)
  for (let index = 9; index < 15; index += 1) set(14 - index, 8, index)
  for (let index = 0; index < 8; index += 1) set(size - 1 - index, 8, index)
  for (let index = 8; index < 15; index += 1) set(8, size - 15 + index, index)
  matrix[size - 8][8] = true
  reserved[size - 8][8] = true
}

function reserveFormat(matrix, reserved, size) {
  for (let index = 0; index < 9; index += 1) {
    if (index !== 6) reserved[8][index] = reserved[index][8] = true
  }
  for (let index = 0; index < 8; index += 1) {
    reserved[size - 1 - index][8] = true
    reserved[8][size - 1 - index] = true
  }
  reserved[size - 8][8] = true
  matrix[size - 8][8] = true
}

function drawVersion(matrix, reserved, version) {
  if (version < 7) return
  const bits = bchRemainder(version, 12, 0x1f25) | (version << 12)
  const size = matrix.length
  for (let index = 0; index < 18; index += 1) {
    const value = ((bits >>> index) & 1) === 1
    const first = size - 11 + (index % 3)
    const second = Math.floor(index / 3)
    matrix[second][first] = matrix[first][second] = value
    reserved[second][first] = reserved[first][second] = true
  }
}

function createFunctionMatrix(size, version, alignment) {
  const matrix = Array.from({ length: size }, () => Array(size).fill(false))
  const reserved = Array.from({ length: size }, () => Array(size).fill(false))
  const set = (row, column, value) => {
    matrix[row][column] = value
    reserved[row][column] = true
  }
  const finder = (top, left) => {
    for (let row = -1; row <= 7; row += 1) {
      for (let column = -1; column <= 7; column += 1) {
        const targetRow = top + row
        const targetColumn = left + column
        if (targetRow < 0 || targetRow >= size || targetColumn < 0 || targetColumn >= size) continue
        const value =
          row >= 0 &&
          row <= 6 &&
          column >= 0 &&
          column <= 6 &&
          (row === 0 ||
            row === 6 ||
            column === 0 ||
            column === 6 ||
            (row >= 2 && row <= 4 && column >= 2 && column <= 4))
        set(targetRow, targetColumn, value)
      }
    }
  }
  finder(0, 0)
  finder(0, size - 7)
  finder(size - 7, 0)
  for (let index = 8; index < size - 8; index += 1) {
    set(6, index, index % 2 === 0)
    set(index, 6, index % 2 === 0)
  }
  for (const row of alignment) {
    for (const column of alignment) {
      if (reserved[row][column]) continue
      for (let rowOffset = -2; rowOffset <= 2; rowOffset += 1) {
        for (let columnOffset = -2; columnOffset <= 2; columnOffset += 1) {
          const distance = Math.max(Math.abs(rowOffset), Math.abs(columnOffset))
          set(row + rowOffset, column + columnOffset, distance !== 1)
        }
      }
    }
  }
  reserveFormat(matrix, reserved, size)
  drawVersion(matrix, reserved, version)
  return { matrix, reserved }
}

function placeData(matrix, reserved, bits, mask) {
  let offset = 0
  const size = matrix.length
  for (let right = size - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5
    for (let vertical = 0; vertical < size; vertical += 1) {
      const upward = ((right + 1) & 2) === 0
      const row = upward ? size - 1 - vertical : vertical
      for (let index = 0; index < 2; index += 1) {
        const column = right - index
        if (reserved[row][column]) continue
        const bit = offset < bits.length && bits[offset] === 1
        matrix[row][column] = bit !== maskAt(mask, row, column)
        offset += 1
      }
    }
  }
}

function penalty(matrix) {
  const lines = [...matrix, ...matrix[0].map((_, column) => matrix.map((row) => row[column]))]
  let score = 0
  lines.forEach((line) => {
    let run = 1
    let previous = line[0]
    for (let index = 1; index < line.length; index += 1) {
      if (line[index] === previous) run += 1
      else {
        if (run >= 5) score += run - 2
        previous = line[index]
        run = 1
      }
    }
    if (run >= 5) score += run - 2
    const text = line.map(Number).join('')
    for (let offset = 0; offset <= text.length - 11; offset += 1) {
      const sample = text.slice(offset, offset + 11)
      if (sample === '00001011101' || sample === '10111010000') score += 40
    }
  })
  for (let row = 0; row < matrix.length - 1; row += 1) {
    for (let column = 0; column < matrix.length - 1; column += 1) {
      const value = matrix[row][column]
      if (
        matrix[row][column + 1] === value &&
        matrix[row + 1][column] === value &&
        matrix[row + 1][column + 1] === value
      )
        score += 3
    }
  }
  const dark = matrix.flat().filter(Boolean).length
  return (
    score + Math.floor(Math.abs(dark * 20 - matrix.length ** 2 * 10) / matrix.length ** 2 / 1) * 10
  )
}

export function encodeQrMatrix(text) {
  const bytes = [...new TextEncoder().encode(text)]
  const version = versions.findIndex((candidate) => bytes.length * 8 + 12 <= candidate.data * 8)
  if (version < 0) throw new RangeError('QR payload exceeds version 9-L byte capacity.')
  const spec = versions[version]
  const size = 21 + version * 4
  const encoded = codewords(bytes, spec)
  const remainder = [0, 7, 7, 7, 7, 7, 0, 0, 0][version]
  const bits = encoded.flatMap((value) =>
    Array.from({ length: 8 }, (_, bit) => (value >>> (7 - bit)) & 1),
  )
  bits.push(...Array(remainder).fill(0))
  const base = createFunctionMatrix(size, version + 1, spec.alignment)
  let best
  let bestScore = Infinity
  for (let mask = 0; mask < 8; mask += 1) {
    const matrix = base.matrix.map((row) => [...row])
    const reserved = base.reserved.map((row) => [...row])
    placeData(matrix, reserved, bits, mask)
    drawFormat(matrix, reserved, size, mask)
    const score = penalty(matrix)
    if (score < bestScore) {
      best = matrix
      bestScore = score
    }
  }
  return { size, modules: best }
}
