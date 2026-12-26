export type LocalEvaluator = 'lines' | 'binary';

export function localExample(name?: LocalEvaluator | null) {
  if (name === 'lines')
    return {
      title: 'Matching lines',
      instructions:
        'Upload UTF-8 text up to 64 KB, one item per line. Each distinct line that matches the phase annotations earns one point. Include the final newline.',
      sample: '/examples/matching-lines.txt',
      predictions: '1\n2\n2\n99\n10\n',
      expected: 3,
      max: 65536,
    };
  return {
    title: 'Binary accuracy',
    instructions: 'This local evaluator checks eight binary predictions in a file up to 64 KB.',
    sample: '/examples/predictions.json',
    predictions: '[0,1,1,0,1,0,1,1]',
    expected: 87.5,
    max: 100,
  };
}
